"""What the forms that make a contract are filled in with from its PDF, as an add-on reads it
(wad/contract_reading.py), and the view they send it to."""

import dataclasses
import datetime
import decimal
from typing import Any
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from wad import addons, contract_reading, uploads, views
from wad.contract_reading import Found, Reading
from wad.models import Buyer, Contract, Seller
from wad.tests.contract_pdfs import CONTRACT, ReadsContracts, contract
from wad.tests.invoice_pdfs import pdf

D = decimal.Decimal
NIP = "5206611611"

# What CONTRACT fills in for an account without a seller or a buyer of it.
FILLED = {
    "nip": NIP,
    "buyer-name": "Muster GmbH",
    "buyer-address": "Musterstr. 1\n10115 Berlin",
    "buyer-country": "DE",
    "buyer-type": "business",
    "buyer-tax_id": "811111111",
    "buyer-email": "billing@example.com",
    "name": "Muster GmbH",
    "start_date": "2027-01-01",
    "end_date": "2027-12-31",
    "unit": "day",
    "max_working_days": "220",
    "currency": "EUR",
    "rate": "750.50",
    "working_hours_per_day": "7",
}


class ContractReadingTestCase(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.other = User.objects.create_user(username="other")
        self.client.force_login(self.user)

    def _install(self, *installed: ReadsContracts) -> None:
        self.enterContext(patch.object(addons, "installed", return_value=list(installed)))

    def _seller(self, user: User | None = None, nip: str = NIP) -> Seller:
        return Seller.objects.create(user=user or self.user, name="Seller", country="PL", nip=nip)

    def _buyer(self, user: User | None = None, tax_id: str = "811111111", country: str = "DE") -> Buyer:
        return Buyer.objects.create(user=user or self.user, name="Muster GmbH", country=country, tax_id=tax_id)


class ReadTests(ContractReadingTestCase):
    """What each of the forms' fields is filled in with."""

    def _found(self, found: Found) -> Reading:
        with patch.object(addons, "installed", return_value=[ReadsContracts(found)]):
            return contract_reading.read(self.user, pdf())

    def _read(self, **stated: Any) -> Reading:  # noqa: ANN401
        return self._found(Found(contract(**stated)))

    def _left_out(self, **stated: Any) -> set[str]:  # noqa: ANN401
        """The fields of CONTRACT that it no longer fills in, the rest being as they were."""
        fields = self._read(**stated).fields
        assert fields.items() <= FILLED.items()

        return FILLED.keys() - fields.keys()

    def test_a_contract_fills_in_what_it_states(self) -> None:
        assert self._read() == Reading(FILLED, [], {})

    def test_what_the_contract_does_not_state_is_left_out(self) -> None:
        assert self._found(Found(contract_reading.Contract())) == Reading({}, [], {})

        for name, fields in {
            "seller_nip": {"nip"},
            "buyer_name": {"buyer-name", "name"},
            "buyer_address": {"buyer-address"},
            "buyer_business": {"buyer-type"},
            "buyer_tax_id": {"buyer-tax_id"},
            "buyer_email": {"buyer-email"},
            "start_date": {"start_date"},
            "end_date": {"end_date"},
            "unit": {"unit", "max_working_days", "rate"},
            "rate": {"rate"},
            "currency": {"currency", "rate"},
            "hours_per_day": {"working_hours_per_day"},
            "max_working_days": {"max_working_days"},
        }.items():
            with self.subTest(name):
                assert self._left_out(**{name: getattr(contract_reading.Contract(), name)}) == fields

    def test_what_the_forms_do_not_offer_is_left_out(self) -> None:
        for stated, fields in (
            ({"seller_nip": "5206611612"}, {"nip"}),
            ({"unit": "none"}, {"unit", "max_working_days", "rate"}),
            ({"unit": "month"}, {"unit", "max_working_days", "rate"}),
            ({"currency": "XXX"}, {"currency", "rate"}),
            ({"rate": D("1E+1000000000")}, {"rate"}),
            ({"rate": D("1E-1000000000")}, {"rate"}),
        ):
            with self.subTest(stated):
                assert self._left_out(**stated) == fields

    def test_a_tax_number_of_no_country_known_stays_as_the_contract_writes_it(self) -> None:
        for country in ("", "XX"):
            with self.subTest(country):
                fields = self._read(buyer_country=country).fields

                expected = {**FILLED, "buyer-tax_id": "DE 811 111 111"}
                del expected["buyer-country"]
                assert fields == expected

    def test_a_name_longer_than_a_contract_s_is_the_buyer_s_alone(self) -> None:
        longest, longer = "A" * 200, "A" * 201

        assert self._read(buyer_name=longest).fields["name"] == longest
        fields = self._read(buyer_name=longer).fields
        assert fields["buyer-name"] == longer
        assert "name" not in fields

    def test_codes_and_texts_are_written_as_the_forms_have_them(self) -> None:
        fields = self._read(buyer_country="de", currency="eur", buyer_name="Muster\n  GmbH ").fields

        assert fields == FILLED

    def test_the_cap_and_the_rate_go_with_the_unit(self) -> None:
        both = {"max_working_days": 220, "max_hours_per_month": 160}
        for unit, caps in (
            ("day", {"max_working_days": "220"}),
            ("hour", {"max_hours_per_month": "160"}),
            ("", {}),
        ):
            with self.subTest(unit):
                fields = self._read(unit=unit, **both).fields

                assert {name: value for name, value in fields.items() if name in both} == caps
                assert ("rate" in fields) == bool(unit)

    def test_a_rate_is_written_in_full(self) -> None:
        assert self._read(rate=D("1E+3")).fields["rate"] == "1000"

    def test_a_private_person_has_no_tax_number(self) -> None:
        fields = self._read(buyer_business=False).fields

        assert fields["buyer-type"] == "private"
        assert "buyer-tax_id" not in fields

    def test_the_ryczalt_rate_is_never_filled_in(self) -> None:
        self._seller()

        read = self._found(Found(contract(), {"ryczalt_rate": "12%"}))

        assert "ryczalt_rate" not in {*read.fields, *read.sources}

    def test_the_seller_with_the_contract_s_nip_is_chosen(self) -> None:
        self._seller(nip="")
        seller = self._seller()

        read = self._read()

        assert read.fields == {**FILLED, "seller": str(seller.pk)}
        assert read.notes == []

    def test_no_seller_has_the_contract_s_nip(self) -> None:
        """Another account's is not found. An account without a seller, which the wizard sets up, is not
        told of it, nor is one whose sellers have no NIP, or whose contract states no valid one."""
        self._seller(self.other)
        assert self._read() == Reading(FILLED, [], {})

        self._seller(nip="")
        assert self._read() == Reading(FILLED, [], {})

        self._seller(nip="1234563218")
        assert self._read() == Reading(FILLED, [contract_reading.OTHER_NIP], {})
        assert self._read(seller_nip="5206611612").notes == []

    def test_two_sellers_with_the_contract_s_nip(self) -> None:
        self._seller()
        self._seller()

        assert self._read() == Reading(FILLED, [], {})

    def test_the_buyer_with_the_contract_s_tax_number_is_chosen(self) -> None:
        """However either is written. An EU country's is filled in without its prefix, any other's as the
        contract writes it."""
        for country, stored, stated, filled in (
            ("DE", "811111111", "DE 811 111 111", "811111111"),
            ("DE", "de811111111", "811.111.111", "811111111"),
            ("GR", "123456789", "EL 123456789", "123456789"),
            ("PL", "1234563218", "PL 123-456-32-18", "1234563218"),
            ("CH", "CHE-123.456.789", "che 123 456 789", "che 123 456 789"),
            ("GB", "123456789", "GB 123 456 789", "GB 123 456 789"),
            ("GB", "GB123456789", "123 456 789", "123 456 789"),
            ("XI", "123456789", "XI 123 456 789", "XI 123 456 789"),
            ("XI", "GB123456789", "XI 123 456 789", "XI 123 456 789"),
        ):
            with self.subTest(stored=stored, stated=stated):
                buyer = self._buyer(tax_id=stored, country=country)

                read = self._read(buyer_country=country.lower(), buyer_tax_id=stated)

                assert read.fields["buyer"] == str(buyer.pk)
                assert read.fields["buyer-tax_id"] == filled
                assert read.notes == []
                buyer.delete()

    def test_no_buyer_has_the_contract_s_country_and_tax_number(self) -> None:
        """One is never found by its name, which every buyer here shares with the contract's, nor is
        another account's."""
        self._buyer(self.other)
        self._buyer(country="AT")
        self._buyer(tax_id="822222222")
        self._buyer(tax_id="")

        assert self._read() == Reading(FILLED, [], {})
        self._buyer()
        for stated in ({"buyer_tax_id": ""}, {"buyer_tax_id": "DE"}, {"buyer_country": ""}):
            with self.subTest(stated):
                read = self._read(**stated)

                assert "buyer" not in read.fields
                assert read.fields["buyer-name"] == "Muster GmbH"
                assert read.notes == []

    def test_an_irish_number_is_told_from_another_by_its_sign(self) -> None:
        self._buyer(tax_id="8*12345A", country="IE")

        assert "buyer" not in self._read(buyer_country="IE", buyer_tax_id="IE8+12345A").fields
        assert "buyer" in self._read(buyer_country="IE", buyer_tax_id="IE 8*12345A").fields

    def test_two_buyers_with_the_contract_s_tax_number(self) -> None:
        """Nothing of the buyer is filled in but the contract's name."""
        self._buyer()
        self._buyer(tax_id="DE811111111")

        read = self._found(Found(contract(), {"buyer_tax_id": "USt-IdNr.", "buyer_name": "Muster GmbH"}))

        assert not [name for name in read.fields if name.startswith("buyer")]
        assert read.fields["name"] == "Muster GmbH"
        assert read.notes == [contract_reading.SEVERAL_BUYERS]
        assert read.sources == {"name": "Muster GmbH"}

    def test_each_field_comes_with_the_words_it_was_read_from(self) -> None:
        self._seller()
        self._buyer()
        names = [field.name for field in dataclasses.fields(CONTRACT)]

        by_unit = [
            self._found(Found(contract(unit=unit, max_hours_per_month=160), {name: f"The {name}" for name in names}))
            for unit in ("day", "hour")
        ]

        for read in by_unit:
            assert read.sources.keys() == read.fields.keys()
        assert by_unit[0].sources | by_unit[1].sources == {
            "nip": "The seller_nip",
            "seller": "The seller_nip",
            "buyer": "The buyer_tax_id",
            "buyer-name": "The buyer_name",
            "buyer-address": "The buyer_address",
            "buyer-country": "The buyer_country",
            "buyer-type": "The buyer_business",
            "buyer-tax_id": "The buyer_tax_id",
            "buyer-email": "The buyer_email",
            "name": "The buyer_name",
            "start_date": "The start_date",
            "end_date": "The end_date",
            "unit": "The unit",
            "max_working_days": "The max_working_days",
            "max_hours_per_month": "The max_hours_per_month",
            "currency": "The currency",
            "rate": "The rate",
            "working_hours_per_day": "The hours_per_day",
        }

    def test_words_are_cut_and_those_of_a_field_left_out_dropped(self) -> None:
        read = self._found(Found(contract(currency=""), {"buyer_email": "9" * 201, "rate": "750.50", "currency": "?"}))

        assert read.sources == {"buyer-email": "9" * 200}

    def test_the_addon_s_notes_come_first(self) -> None:
        self._seller(nip="1234563218")
        self._buyer()
        self._buyer()

        read = self._found(Found(contract(), notes=["Page 2 can't be read."]))

        assert read.notes == ["Page 2 can't be read.", contract_reading.OTHER_NIP, contract_reading.SEVERAL_BUYERS]

    def test_a_reader_that_found_no_contract(self) -> None:
        for notes, said in (([contract_reading.BUSY], [contract_reading.BUSY]), ([], [contract_reading.UNREADABLE])):
            with self.subTest(notes):
                assert self._found(Found(None, notes=notes)) == Reading({}, said, {})

    def test_the_first_addon_with_a_reader_is_used(self) -> None:
        first, second = (ReadsContracts(Found(contract(buyer_name=name))) for name in ("First", "Second"))
        self._install(ReadsContracts(None), first, second)

        assert contract_reading.read(self.user, pdf()).fields["name"] == "First"
        assert second.given == []


class RequestTests(ContractReadingTestCase):
    """Whose request is answered, which file is taken, and which fields the forms' checks take out."""

    def _sent(self, content: bytes | None = None):  # noqa: ANN202
        data = {} if content is None else {"file": SimpleUploadedFile("contract.pdf", content)}

        return self.client.post(reverse("contract_read"), data)

    def _answer(self, **stated: Any) -> dict[str, Any]:  # noqa: ANN401
        """What the forms are sent of CONTRACT but for what is given, each field with its words."""
        words = {field.name: "Words" for field in dataclasses.fields(CONTRACT)}
        with (
            patch.object(addons, "installed", return_value=[ReadsContracts(Found(contract(**stated), words))]),
            patch.object(views, "CONTRACT_READS", 100),
        ):
            response = self._sent(pdf())
        assert response.status_code == 200

        return response.json()

    def test_a_contract_fills_in_the_forms_and_nothing_is_stored(self) -> None:
        addon = ReadsContracts(Found(CONTRACT, {"rate": "EUR 750.50 per day"}, ["Page 2 can't be read."]))
        self._install(addon)
        content = pdf()

        response = self._sent(content)

        assert response.json() == {
            "fields": FILLED,
            "notes": ["Page 2 can't be read."],
            "sources": {"rate": "EUR 750.50 per day"},
        }
        assert addon.given == [content]
        for model in (Seller, Buyer, Contract):
            assert not model.objects.exists()

    def test_what_a_form_would_refuse_is_left_out_with_its_words(self) -> None:
        for stated, field in (
            ({"end_date": CONTRACT.start_date}, "end_date"),
            ({"start_date": datetime.date(1900, 1, 1)}, "start_date"),
            ({"end_date": datetime.date(9999, 1, 1)}, "end_date"),
            ({"max_working_days": 0}, "max_working_days"),
            ({"max_working_days": 367}, "max_working_days"),
            ({"rate": D(0)}, "rate"),
            ({"rate": D("750.505")}, "rate"),
            ({"rate": D(10) ** 12}, "rate"),
            ({"rate": D("NaN")}, "rate"),
            ({"hours_per_day": 0}, "working_hours_per_day"),
            ({"hours_per_day": 25}, "working_hours_per_day"),
            ({"buyer_tax_id": "DE 12"}, "buyer-tax_id"),
            ({"buyer_email": "billing at example.com"}, "buyer-email"),
            ({"buyer_address": "A" * 513}, "buyer-address"),
        ):
            with self.subTest(stated):
                answer = self._answer(**stated)

                assert answer["fields"] == {name: value for name, value in FILLED.items() if name != field}
                assert answer["sources"].keys() == answer["fields"].keys()

    def test_a_cap_of_hours_a_form_would_refuse_is_left_out(self) -> None:
        for hours, kept in ((0, False), (744, True), (745, False)):
            with self.subTest(hours):
                answer = self._answer(unit="hour", max_hours_per_month=hours)

                assert ("max_hours_per_month" in answer["fields"]) == kept
                assert ("max_hours_per_month" in answer["sources"]) == kept

    def test_a_field_the_forms_ask_for_and_the_contract_lacks_takes_none_out(self) -> None:
        """A missing end date, name, country or type of buyer is an error of the forms too."""
        for stated, left_out in (
            ({"end_date": None}, {"end_date"}),
            (
                {"buyer_name": "", "buyer_country": "", "buyer_business": None, "buyer_tax_id": ""},
                {"name", "buyer-name", "buyer-country", "buyer-type", "buyer-tax_id"},
            ),
        ):
            with self.subTest(stated):
                assert FILLED.keys() - self._answer(**stated)["fields"].keys() == left_out

    def test_a_buyer_found_stays_where_its_tax_number_is_refused(self) -> None:
        buyer = self._buyer(tax_id="12")

        answer = self._answer(buyer_tax_id="DE 12")

        assert answer["fields"]["buyer"] == str(buyer.pk)
        assert "buyer-tax_id" not in answer["fields"]

    def test_an_account_no_addon_reads_contracts_for(self) -> None:
        assert self._sent(pdf()).status_code == 404

        self._install(ReadsContracts(None))
        assert self._sent(pdf()).status_code == 404

    def test_an_addon_without_a_note_is_given_no_pdf(self) -> None:
        """The forms would not say who reads it."""
        addon = ReadsContracts(Found(CONTRACT))
        self._install(addon)

        with patch.object(ReadsContracts, "NOTE", ""):
            assert self._sent(pdf()).status_code == 404

        assert addon.given == []

    def test_only_the_form_making_a_contract_offers_the_upload(self) -> None:
        """Also drawn again after it was refused, still knowing what a PDF filled in."""
        seller, buyer = self._seller(), self._buyer()
        made = Contract.objects.create(
            user=self.user,
            seller=seller,
            buyer=buyer,
            name="Made",
            start_date=datetime.date(2027, 1, 1),
            end_date=datetime.date(2027, 12, 31),
        )
        self._install(ReadsContracts(Found(CONTRACT)))
        new = reverse("contract_create")
        refused = self.client.post(new, {"contract_filled": '{"unit": "hour"}'})

        for page in (self.client.get(new), refused):
            self.assertContains(page, f'data-reads="{reverse("contract_read")}"', count=1)
            self.assertContains(page, f'<p id="file-note" class="field-note">{ReadsContracts.NOTE}</p>', html=True)
        self.assertContains(refused, 'value="{&quot;unit&quot;: &quot;hour&quot;}"')
        self.assertNotContains(self.client.get(reverse("contract_settings", kwargs={"pk": made.pk})), "data-reads")

        self._install()
        for script in ("data-reads", "contract-pdf", "fill-in", "new-buyer-address"):
            self.assertNotContains(self.client.get(new), script)

    def test_the_files_the_forms_refuse(self) -> None:
        addon = ReadsContracts(Found(CONTRACT))
        self._install(addon)

        for content, refusal in (
            (None, "Choose a PDF file."),
            (b"PK an archive", "Choose a PDF file."),
            (b"%PDF-" + b"0" * uploads.LARGEST, "Choose a file under 5 MB."),
        ):
            with self.subTest(refusal):
                assert self._sent(content).json() == {"errors": {"file": refusal}}
        assert addon.given == []

    def test_one_account_is_limited_to_so_many_an_hour(self) -> None:
        """A file refused before it is read doesn't count, and the next is not read."""
        addon = ReadsContracts(Found(CONTRACT))
        self._install(addon)

        with patch.object(views, "CONTRACT_READS", 1):
            self._sent(b"PK an archive")
            assert self._sent(pdf()).json()["fields"] == FILLED

            refused = self._sent(pdf())

        assert refused.status_code == 429
        assert refused.json() == {"fields": {}, "notes": [views.TOO_MANY_READS], "sources": {}}
        assert len(addon.given) == 1

    def test_a_visitor_and_a_request_from_elsewhere(self) -> None:
        self._install(ReadsContracts(Found(CONTRACT)))
        address = reverse("contract_read")
        assert Client().post(address).status_code == 302

        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        assert strict.post(address).status_code == 403

    def test_only_a_post_is_answered(self) -> None:
        self._install(ReadsContracts(Found(CONTRACT)))

        assert self.client.get(reverse("contract_read")).status_code == 405
