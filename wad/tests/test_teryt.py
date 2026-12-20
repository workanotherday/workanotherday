"""The home address's places from the TERYT register: what the dropdowns are offered, and how the
register's files become the data the migrations load.

The test database holds the register as the migrations loaded it, so the offers are checked against
real places, ones that have not changed in decades.
"""

from __future__ import annotations

import json
import lzma
import re
import zipfile
from io import StringIO
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from wad import teryt
from wad.management.commands import build_teryt
from wad.models import Street, Town

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

WROCLAW = {
    "residence_voivodeship": "dolnośląskie",
    "residence_county": "Wrocław",
    "residence_commune": "Wrocław",
    "residence_town": "Wrocław",
}


class OptionsTests(TestCase):
    def test_a_voivodeships_powiaty_are_offered_whole(self) -> None:
        counties = teryt.options("residence_county", WROCLAW, "")

        assert len(counties) == 30
        assert {"Wrocław", "wrocławski", "świdnicki", "Legnica"} <= set(counties)
        assert "warszawski zachodni" not in counties

    def test_a_gmina_miejska_and_wiejska_of_one_name_are_one_option(self) -> None:
        """An address cannot tell them apart, nor the return."""
        place = {"residence_voivodeship": "mazowieckie", "residence_county": "garwoliński"}

        assert teryt.options("residence_commune", place, "garwolin") == ["Garwolin"]

    def test_a_towns_offered_are_its_gminas(self) -> None:
        place = {**WROCLAW, "residence_county": "wrocławski", "residence_commune": "Długołęka"}

        assert teryt.options("residence_town", place, "mirk") == ["Mirków"]

    def test_a_city_holds_the_streets_of_its_districts(self) -> None:
        """The register files a street of Wrocław under its delegatura, and of Warsaw under its dzielnica."""
        assert "Krzycka" in teryt.options("residence_street", WROCLAW, "krzycka")

        warsaw = dict.fromkeys(WROCLAW, "Warszawa") | {"residence_voivodeship": "mazowieckie"}
        assert teryt.options("residence_street", warsaw, "krucza")[0] == "Krucza"

    def test_a_street_typed_with_ul_is_found_without_it(self) -> None:
        """An address on PIT-28 names the street, the field saying it is one."""
        assert teryt.options("residence_street", WROCLAW, "ul. Krzycka")[0] == "Krzycka"

    def test_a_street_typed_with_al_finds_an_aleja_written_out(self) -> None:
        """The register writes "al." in some towns' names and "Aleja" in others'."""
        assert teryt.options("residence_street", WROCLAW, "al. slaska")[0] == "Aleja Śląska"

    def test_the_search_ignores_case_and_accents(self) -> None:
        place = {"residence_voivodeship": "łódzkie", "residence_county": "Łódź", "residence_commune": "Łódź"}

        assert teryt.options("residence_town", place, "LODZ") == ["Łódź"]

    def test_a_name_as_typed_comes_first_then_a_word_starting_so(self) -> None:
        streets = teryt.options("residence_street", WROCLAW, "kopernika")

        assert streets[0] == "Mikołaja Kopernika"

        exact = teryt.options("residence_county", WROCLAW, "wrocław")
        assert exact[0] == "Wrocław"

    def test_nothing_is_offered_under_an_empty_part(self) -> None:
        assert teryt.options("residence_commune", {"residence_voivodeship": "dolnośląskie"}, "") == []

    def test_an_answer_holds_at_most_the_limit(self) -> None:
        assert len(teryt.options("residence_street", WROCLAW, "")) == teryt.LIMIT


class AddressOptionsViewTests(TestCase):
    def setUp(self) -> None:
        self.client.force_login(User.objects.create_user(username="owner"))

    def test_the_options_are_a_list_of_names(self) -> None:
        response = self.client.get(
            reverse("address_options", args=["residence_commune"]),
            {"residence_voivodeship": "dolnośląskie", "residence_county": "wrocławski", "q": "dlugol"},
        )

        assert response.json() == {"options": ["Długołęka"]}

    def test_a_field_the_register_does_not_offer_is_not_found(self) -> None:
        for field in ("residence_voivodeship", "residence_postcode", "name"):
            assert self.client.get(reverse("address_options", args=[field])).status_code == 404, field

    def test_a_visitor_not_logged_in_is_sent_to_log_in(self) -> None:
        self.client.logout()

        response = self.client.get(reverse("address_options", args=["residence_county"]))

        assert response.status_code == 302


class PlaceTests(TestCase):
    """The województwo, powiat and gmina of an address taken from elsewhere, as far as the register
    settles them."""

    def test_a_town_of_one_name_gives_all_three(self) -> None:
        assert teryt.place("Wrocław", "") == {
            "residence_voivodeship": "dolnośląskie",
            "residence_county": "Wrocław",
            "residence_commune": "Wrocław",
        }

    def test_a_street_tells_places_of_one_name_apart(self) -> None:
        """Warszawa is also a village in pomorskie, which has no Krucza; the street is matched
        as written in an address, with its "ul." or not."""
        city = {"residence_voivodeship": "mazowieckie", "residence_county": "Warszawa", "residence_commune": "Warszawa"}

        assert teryt.place("Warszawa", "Krucza") == city
        assert teryt.place("Warszawa", "ul. Krucza") == city
        assert teryt.place("Warszawa", "") == {}

    def test_only_what_the_places_share_is_given(self) -> None:
        """Every Długołęka in dolnośląskie lies in one powiat and gmina, but the name is also a
        village elsewhere, so nothing is shared without a street."""
        assert teryt.place("Długołęka", "") == {}

    def test_a_town_the_register_does_not_hold_gives_nothing(self) -> None:
        assert teryt.place("Nigdzie", "Polna") == {}

    def test_the_view_answers_with_the_place(self) -> None:
        self.client.force_login(User.objects.create_user(username="owner"))

        response = self.client.get(reverse("address_place"), {"town": "Wrocław", "street": "Krzycka"})

        assert response.json() == {
            "place": {
                "residence_voivodeship": "dolnośląskie",
                "residence_county": "Wrocław",
                "residence_commune": "Wrocław",
            }
        }

    def test_the_view_answers_only_a_get(self) -> None:
        self.client.force_login(User.objects.create_user(username="owner"))

        response = self.client.post(reverse("address_place"), {"town": "Wrocław"})

        assert response.status_code == 405


class ElsewhereTests(TestCase):
    def test_a_powiat_and_gmina_where_the_register_has_them_pass(self) -> None:
        assert teryt.elsewhere(WROCLAW) == {}

    def test_a_name_the_register_does_not_hold_is_kept(self) -> None:
        """Typed before the lists, as the tax administration writes it."""
        typed = {**WROCLAW, "residence_county": "M. WROCŁAW", "residence_commune": "M. WROCŁAW"}

        assert teryt.elsewhere(typed) == {}

    def test_a_powiat_in_another_voivodeship_is_refused(self) -> None:
        moved = {**WROCLAW, "residence_voivodeship": "mazowieckie"}

        assert teryt.elsewhere(moved) == {"residence_county": "Choose a powiat in your województwo."}

    def test_a_gmina_in_another_powiat_is_refused(self) -> None:
        moved = {**WROCLAW, "residence_county": "wrocławski"}

        assert teryt.elsewhere(moved) == {"residence_commune": "Choose a gmina in your powiat."}


TERC = """WOJ;POW;GMI;RODZ;NAZWA;NAZWA_DOD;STAN_NA
02;;;;DOLNOŚLĄSKIE;województwo;2026-01-01
02;23;;;wrocławski;powiat;2026-01-01
02;23;01;2;Długołęka;gmina wiejska;2026-01-01
02;23;02;3;Siechnice;gmina miejsko-wiejska;2026-01-01
02;23;02;4;Siechnice;miasto;2026-01-01
02;23;02;5;Siechnice;obszar wiejski;2026-01-01
02;64;;;Wrocław;miasto na prawach powiatu;2026-01-01
02;64;01;1;Wrocław;gmina miejska;2026-01-01
02;64;02;9;Wrocław-Krzyki;delegatura;2026-01-01
"""

SIMC = """WOJ;POW;GMI;RODZ_GMI;RM;MZ;NAZWA;SYM;SYMPOD;STAN_NA
02;23;01;2;01;1;Mirków;0000001;0000001;2026-01-01
02;23;01;2;00;1;Górki;0000002;0000001;2026-01-01
02;23;01;2;01;1;Wola;0000003;0000003;2026-01-01
02;23;01;2;01;1;Wola;0000004;0000004;2026-01-01
02;23;02;4;96;1;Siechnice;0000005;0000005;2026-01-01
02;64;01;1;96;1;Wrocław;0000010;0000010;2026-01-01
02;64;02;9;98;1;Wrocław-Krzyki;0000011;0000011;2026-01-01
"""

LONG_NAME = "Rondo " + "W" * 60

ULIC = f"""WOJ;POW;GMI;RODZ_GMI;SYM;SYM_UL;CECHA;NAZWA_1;NAZWA_2;STAN_NA
02;23;01;2;0000001;00001;ul.;Wrocławska;;2026-12-01
02;23;01;2;0000002;00002;ul.;Polna;;2026-12-01
02;23;01;2;0000003;00003;ul.;Leśna;;2026-12-01
02;23;01;2;0000004;00002;ul.;Polna;;2026-12-01
02;23;02;4;0000005;00004;al.;Jana Pawła II;;2026-12-01
02;23;02;4;0000005;00005;ul.;Mickiewicza;Adama;2026-12-01
02;23;02;4;0000005;00006;;Plac Teatralny;;2026-12-01
02;64;02;9;0000011;00007;ul.;Krzycka;;2026-12-01
02;64;01;1;0000010;00008;;{LONG_NAME};;2026-12-01
"""

BUILT = {
    "dolnośląskie": {
        "wrocławski": {
            "Długołęka": {"Mirków": ["Polna", "Wrocławska"], "Wola": ["Leśna", "Polna"]},
            "Siechnice": {"Siechnice": ["Adama Mickiewicza", "Plac Teatralny", "al. Jana Pawła II"]},
        },
        "Wrocław": {"Wrocław": {"Wrocław": ["Krzycka"]}},
    }
}


def _downloads(directory: Path, date: str = "2027-01-15") -> list[Path]:
    """The three files as GUS's download page gives them: a zip of the CSV and the same as XML."""
    paths = []
    for name, text in (("TERC_Urzedowy", TERC), ("SIMC_Urzedowy", SIMC), ("ULIC_Adresowy", ULIC)):
        path = directory / f"{name}_{date}.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"{name}_{date}.xml", "<not read/>")
            archive.writestr(f"{name}_{date}.csv", "\ufeff" + text)
        paths.append(path)
    return paths


@pytest.fixture
def written(tmp_path: Path) -> Iterator[Path]:
    """Where the command writes, in place of wad/teryt.json.xz and wad/migrations/."""
    with (
        mock.patch.object(teryt, "DATA", tmp_path / "teryt.json.xz"),
        mock.patch.object(build_teryt, "MIGRATIONS", tmp_path),
    ):
        yield tmp_path


@pytest.mark.django_db
class TestBuildTeryt:
    def test_the_file_holds_the_places_by_name(self, written: Path) -> None:
        call_command("build_teryt", *_downloads(written), stdout=StringIO())

        data = json.loads(lzma.decompress((written / "teryt.json.xz").read_bytes()))

        assert data == {"date": "2027-01-15", "voivodeships": BUILT}

    def test_a_migration_loading_it_follows_the_latest(self, written: Path) -> None:
        call_command("build_teryt", *_downloads(written), stdout=StringIO())

        [migration] = written.glob("*_teryt_20270115.py")
        previous = re.search(r'\("wad", "(\d{4})_\w+"\)', migration.read_text())
        assert previous is not None
        assert int(migration.name[:4]) == int(previous[1]) + 1
        assert "migrations.RunPython(teryt.load, migrations.RunPython.noop)" in migration.read_text()

    def test_files_of_two_dates_are_refused(self, written: Path) -> None:
        terc, simc, _ = _downloads(written)
        [ulic] = [path for path in _downloads(written, "2027-02-01") if path.name.startswith("ULIC")]

        with pytest.raises(CommandError, match="all of one date"):
            call_command("build_teryt", terc, simc, ulic)

    def test_a_file_not_named_as_gus_names_it_is_refused(self, written: Path) -> None:
        terc, simc, ulic = _downloads(written)
        renamed = ulic.rename(written / "ULIC_Urzedowy_2027-01-15.zip")

        with pytest.raises(CommandError, match=re.escape("ULIC_Urzedowy_2027-01-15.zip is none of")):
            call_command("build_teryt", terc, simc, renamed)

    def test_loading_replaces_every_town_and_street(self, written: Path) -> None:
        call_command("build_teryt", *_downloads(written), stdout=StringIO())

        editor = SimpleNamespace(connection=connection, quote_name=connection.ops.quote_name)
        teryt.load(apps, editor)  # ty: ignore[invalid-argument-type]

        assert Town.objects.count() == 4
        assert list(Street.objects.filter(town__name="Wrocław").values_list("name", flat=True)) == ["Krzycka"]
        assert teryt.options(
            "residence_town", {**WROCLAW, "residence_county": "wrocławski", "residence_commune": "Długołęka"}, ""
        ) == [
            "Mirków",
            "Wola",
        ]
