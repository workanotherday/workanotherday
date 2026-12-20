"""The home address's places from GUS's TERYT register: the powiaty, gminy, towns and streets the
seller form and the setup wizard offer under the województwo, each narrowed to the one above it.

Kept here rather than asked of GUS, so no address or search leaves the server: `teryt.json.xz`
holds the register's names as `manage.py build_teryt` wrote them from GUS's downloads, and a
migration loads them into `Town` and `Street`, so the `migrate` every deploy runs puts them in
place. docs/teryt.md has the source, its date and licence, and how a refresh is made.

Everything is by name, as PIT-28 states each part and the seller stores it, so what is stored
stays text the user can also type: a town or street the register does not hold, or a value typed
before the lists, is kept as it is.
"""

from __future__ import annotations

import json
import lzma
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Final

from wad.models import Street, Town

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps

DATA: Final = Path(__file__).with_name("teryt.json.xz")

# The home address's fields the register narrows, from the top, by the `Town` column each is.
LEVELS: Final = {
    "residence_voivodeship": "voivodeship",
    "residence_county": "county",
    "residence_commune": "commune",
    "residence_town": "name",
}
STREET: Final = "residence_street"

# The fields offered from the register, each with the fields above it, which narrow it: its options
# are those under their values. The street is a `Street` of the town's.
NARROWED: Final = {
    field: tuple(LEVELS)[:depth]
    for depth, field in enumerate(("residence_county", "residence_commune", "residence_town", STREET), start=1)
}

# The most options one answer holds: more than any województwo has powiaty (42) or any powiat
# gminy (19), so those lists come whole, and enough of a gmina's towns or a town's streets to look
# through while the search narrows them.
LIMIT: Final = 50

# The kind of street a search can open with, which is left out of it: the register writes "ul." in
# no name, and writes an aleja, a plac or an osiedle as "al. Róż" in one town and "Aleja Róż" in
# another, so "ul. Krzycka" finds Krzycka and "al. Róż" finds both.
STREET_WORDS: Final = frozenset(
    {"ul", "ul.", "ulica", "al", "al.", "aleja", "pl", "pl.", "plac", "os", "os.", "osiedle"}
)

# What is refused where the register puts a powiat or a gmina under another województwo or
# powiat than the one chosen.
ELSEWHERE: Final = {
    "residence_county": "Choose a powiat in your województwo.",
    "residence_commune": "Choose a gmina in your powiat.",
}


def folded(text: str) -> str:
    """Text as a search compares it: in lower case and without its accents, so "lodz" finds Łódź,
    as static/js/dropdown.js folds it."""
    decomposed = unicodedata.normalize("NFD", text.lower())

    return "".join(char for char in decomposed if not unicodedata.combining(char)).replace("ł", "l")


def options(field: str, place: Mapping[str, str], query: str) -> list[str]:
    """The names `field` can be, under the values `place` gives the fields above it, with every word
    of `query` in them: those named as typed first, then those with a word starting as the query
    does, each alphabetically, up to LIMIT. None where a field above it is empty."""
    parents = NARROWED[field]
    if not all(place.get(parent) for parent in parents):
        return []

    towns = Town.objects.filter(**{LEVELS[parent]: place[parent] for parent in parents})
    if field == STREET:
        names = Street.objects.filter(town__in=towns).values_list("name", flat=True)
    else:
        names = towns.values_list(LEVELS[field], flat=True)

    return _matching(set(names), query, street=field == STREET)


def _matching(names: Iterable[str], query: str, *, street: bool) -> list[str]:
    words = folded(query).split()
    if street and words and words[0] in STREET_WORDS:
        words = words[1:]

    typed = " ".join(words)
    first = words[0] if words else ""
    ranked = []
    for name in names:
        name_folded = folded(name)
        if all(word in name_folded for word in words):
            starts = any(word.startswith(first) for word in name_folded.split())
            ranked.append((name_folded != typed, not starts, name_folded, name))

    return [name for *_, name in sorted(ranked)[:LIMIT]]


def place(town: str, street: str) -> dict[str, str]:
    """The województwo, powiat and gmina of a town the register holds, by the home address's fields,
    for an address taken from elsewhere (the setup wizard's, from the business's): of the places so
    named, those with the street where one is given and any has it, and of each level only what all
    of them share. "Kraków" gives all three; "Warszawa", also a village in pomorskie, all three with
    a street of the city's, and none without one. Nothing for a town the register does not hold."""
    towns = list(Town.objects.filter(name=" ".join(town.split())))
    wanted = _street_folded(street)
    if wanted:
        having = {
            town_id
            for town_id, name in Street.objects.filter(town__in=towns).values_list("town_id", "name")
            if _street_folded(name) == wanted
        }
        towns = [each for each in towns if each.pk in having] or towns

    found: dict[str, str] = {}
    for field in ("residence_voivodeship", "residence_county", "residence_commune"):
        values = {getattr(each, LEVELS[field]) for each in towns}
        if len(values) != 1:
            break
        found[field] = values.pop()

    return found


def _street_folded(name: str) -> str:
    """A street's name as two ways of writing it compare: folded, and without the kind it opens with."""
    words = folded(name).split()
    if words and words[0] in STREET_WORDS:
        words = words[1:]

    return " ".join(words)


def elsewhere(post_data: Mapping[str, str]) -> dict[str, str]:
    """What to choose instead of a powiat the register puts only in other województwa, or a gmina
    it puts only in other powiaty, by its field.

    Only what the register shows to be wrong is refused. A name it does not hold at all was typed
    before the lists, and stays, as does a gmina under a powiat the register does not hold. The
    town and the street are whatever was typed, many places having no streets in the register and
    some addresses not being in it.
    """
    errors: dict[str, str] = {}
    for field in ELSEWHERE:
        column = LEVELS[field]
        value = " ".join(str(post_data.get(field, "")).split())
        parents = {LEVELS[parent]: str(post_data.get(parent, "")).strip() for parent in NARROWED[field]}
        if (
            value
            and Town.objects.filter(**parents).exists()
            and Town.objects.filter(**{column: value}).exists()
            and not Town.objects.filter(**parents, **{column: value}).exists()
        ):
            errors[field] = ELSEWHERE[field]

    return errors


def load(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Replace every town and street with those `teryt.json.xz` holds, for a migration to run.

    Each migration that loads the register runs this, so a database migrated from nothing loads
    the file once for each, all of them the file as it is now. By SQL rather than the ORM, which
    takes several times as long over 300,000 streets, and would read every town back to cascade
    their deletion to streets already gone.
    """
    towns = []
    streets = []
    for voivodeship, counties in json.loads(lzma.decompress(DATA.read_bytes()))["voivodeships"].items():
        for county, communes in counties.items():
            for commune, places in communes.items():
                for name, street_names in places.items():
                    towns.append((len(towns) + 1, voivodeship, county, commune, name))
                    streets += [(len(towns), street) for street in street_names]

    town_table, street_table = (
        schema_editor.quote_name(apps.get_model("wad", model)._meta.db_table)  # noqa: SLF001
        for model in ("Town", "Street")
    )
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f"DELETE FROM {street_table}")  # noqa: S608
        cursor.execute(f"DELETE FROM {town_table}")  # noqa: S608
        cursor.executemany(
            f"INSERT INTO {town_table} (id, voivodeship, county, commune, name) VALUES (%s, %s, %s, %s, %s)",  # noqa: S608
            towns,
        )
        cursor.executemany(f"INSERT INTO {street_table} (town_id, name) VALUES (%s, %s)", streets)  # noqa: S608
