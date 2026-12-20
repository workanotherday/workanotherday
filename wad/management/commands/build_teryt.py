"""Write `wad/teryt.json.xz` from GUS's TERYT downloads, and a migration that loads it.

Run with the three files docs/teryt.md says to download, as they come:

    uv run manage.py build_teryt TERC_Urzedowy_2026-12-02.zip SIMC_Urzedowy_2026-12-02.zip \
        ULIC_Adresowy_2026-12-02.zip

The file holds only what the home address offers: each województwo's powiaty, their gminy, the
towns in each gmina and the streets of each town, by name, nested in that order.
"""

from __future__ import annotations

import csv
import io
import json
import lzma
import re
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Final

from django.core.management.base import BaseCommand, CommandError
from django.db.migrations.loader import MigrationLoader

from wad import teryt
from wad.models import RESIDENCE_LENGTHS

if TYPE_CHECKING:
    from argparse import ArgumentParser

    from django.core.management.base import CommandParser

# The files, by what each is, as GUS names them: the official TERC and SIMC, and the addressing
# ULIC, which writes the kind of a street only where its name does not already ("Plac Teatralny",
# not "pl. Plac Teatralny").
FILES: Final = {"TERC": "TERC_Urzedowy", "SIMC": "SIMC_Urzedowy", "ULIC": "ULIC_Adresowy"}
FILE_NAME = re.compile(r"(?P<kind>[A-Z]+_[A-Za-z]+)_(?P<date>\d{4}-\d{2}-\d{2})\.zip")

# A gmina in TERC, by its kind: miejska, wiejska, miejsko-wiejska. The other kinds are its parts
# (the town and the countryside of a miejsko-wiejska), Warsaw's dzielnice and the delegatury of
# four other cities, none of which an address names as its gmina.
COMMUNE_KINDS: Final = frozenset({"1", "2", "3"})

# A part of a city in SIMC that has streets of its own in ULIC, Warsaw's dzielnice (95) and the
# delegatury (98), which an address names as the city. Such a city is a powiat of its own.
CITY_PARTS: Final = frozenset({"95", "98"})
CITY = "96"

# The kind of street an address does not write: PIT-28's Ulica is the street's name. The other kinds
# stay, as they tell two streets of a town apart ("Jana Kochanowskiego" and "pl. Jana Kochanowskiego").
UNWRITTEN_KIND = "ul."

# Where the migration loading the file is written.
MIGRATIONS: Final = Path(teryt.__file__).with_name("migrations")
MIGRATION: Final = '''from django.db import migrations

from wad import teryt


class Migration(migrations.Migration):
    """Load the TERYT register as GUS published it on {date} (docs/teryt.md)."""

    dependencies = [
        ("wad", "{previous}"),
    ]

    operations = [
        migrations.RunPython(teryt.load, migrations.RunPython.noop),
    ]
'''


class Command(BaseCommand):
    help = (
        "Write wad/teryt.json.xz from GUS's TERC, SIMC and ULIC downloads (docs/teryt.md), and a "
        "migration that loads it."
    )

    def add_arguments(self, parser: CommandParser | ArgumentParser) -> None:
        parser.add_argument("files", nargs=3, type=Path, help="The three zip files, as GUS names them.")

    def handle(self, *args: str, **options: list[Path]) -> None:  # noqa: ARG002
        by_kind, date = _identified(options["files"])
        data = build(_rows(by_kind["TERC"]), _rows(by_kind["SIMC"]), _rows(by_kind["ULIC"]))
        written = json.dumps({"date": date, **data}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        teryt.DATA.write_bytes(lzma.compress(written.encode(), preset=9 | lzma.PRESET_EXTREME))

        migration = _write_migration(date)
        self.stdout.write(
            f"Wrote {teryt.DATA.name} ({teryt.DATA.stat().st_size:,} bytes) and {migration.name}. "
            "Record the date in docs/teryt.md."
        )


def _identified(files: list[Path]) -> tuple[dict[str, Path], str]:
    """The files by what each is, and the date they were published on, which has to be one."""
    by_kind = {}
    dates = set()
    for path in files:
        match = FILE_NAME.fullmatch(path.name)
        if match is None or match["kind"] not in FILES.values():
            message = f"{path.name} is none of {', '.join(f'{name}_<date>.zip' for name in FILES.values())}."
            raise CommandError(message)
        by_kind[next(kind for kind, name in FILES.items() if name == match["kind"])] = path
        dates.add(match["date"])

    if len(by_kind) != len(FILES) or len(dates) != 1:
        message = f"Give {', '.join(FILES.values())}, each once and all of one date."
        raise CommandError(message)

    return by_kind, dates.pop()


def _rows(path: Path) -> list[dict[str, str]]:
    """The rows of the CSV in a downloaded zip, which also holds the same as XML."""
    with zipfile.ZipFile(path) as archive:
        name = next(name for name in archive.namelist() if name.endswith(".csv"))
        text = archive.read(name).decode("utf-8-sig")

    return list(csv.DictReader(io.StringIO(text), delimiter=";"))


def build(
    terc: list[dict[str, str]], simc: list[dict[str, str]], ulic: list[dict[str, str]]
) -> dict[str, dict[str, dict[str, dict[str, dict[str, list[str]]]]]]:
    """Each województwo's powiaty, gminy, towns and their streets, by name, from the rows of TERC,
    SIMC and ULIC.

    A town is a place SIMC counts as one of its own (its SYMPOD is itself), but for the dzielnice
    and delegatury, whose streets are the city's. A street of a part of a place is its place's.
    Two places of one name in one gmina are one, and so are a gmina miejska and a gmina wiejska of
    one name in one powiat, which an address cannot tell apart either. A name too long for PIT-28
    to take is left out, to be typed short.
    """
    voivodeships = {row["WOJ"]: row["NAZWA"].lower() for row in terc if not row["POW"]}
    counties = {(row["WOJ"], row["POW"]): row["NAZWA"] for row in terc if row["POW"] and not row["GMI"]}
    communes = {(row["WOJ"], row["POW"], row["GMI"]): row["NAZWA"] for row in terc if row["RODZ"] in COMMUNE_KINDS}

    places = {row["SYM"]: row for row in simc}
    cities = {(row["WOJ"], row["POW"]): row["SYM"] for row in simc if row["RM"] == CITY and row["RODZ_GMI"] == "1"}

    def town_of(symbol: str) -> str:
        place = places[symbol]
        if place["RM"] in CITY_PARTS:
            return cities[place["WOJ"], place["POW"]]
        while place["SYMPOD"] != place["SYM"]:
            place = places[place["SYMPOD"]]
        return place["SYM"]

    streets = defaultdict(set)
    for row in ulic:
        kind = "" if row["CECHA"] == UNWRITTEN_KIND else row["CECHA"]
        street = " ".join(part for part in (kind, row["NAZWA_2"], row["NAZWA_1"]) if part)
        if len(street) <= RESIDENCE_LENGTHS["residence_street"]:
            streets[town_of(row["SYM"])].add(street)

    tree: dict[str, dict[str, dict[str, dict[str, set[str]]]]] = {}
    for symbol, place in places.items():
        if place["SYMPOD"] != symbol or place["RM"] in CITY_PARTS:
            continue
        commune = place["WOJ"], place["POW"], place["GMI"]
        names = (voivodeships[place["WOJ"]], counties[commune[:2]], communes[commune], place["NAZWA"])
        tree.setdefault(names[0], {}).setdefault(names[1], {}).setdefault(names[2], {}).setdefault(
            names[3], set()
        ).update(streets[symbol])

    return {
        "voivodeships": {
            voivodeship: {
                county: {
                    commune: {town: sorted(names) for town, names in towns.items()}
                    for commune, towns in county_communes.items()
                }
                for county, county_communes in voivodeship_counties.items()
            }
            for voivodeship, voivodeship_counties in tree.items()
        }
    }


def _write_migration(date: str) -> Path:
    """A migration loading the file, after the latest of the app's, numbered after it."""
    previous = max(
        name for app, name in MigrationLoader(None, ignore_no_migrations=True).graph.leaf_nodes() if app == "wad"
    )
    path = MIGRATIONS / f"{int(previous[:4]) + 1:04d}_teryt_{date.replace('-', '')}.py"
    path.write_text(MIGRATION.format(date=date, previous=previous))

    return path
