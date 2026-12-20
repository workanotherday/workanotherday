# TERYT: the home address's places

`wad/teryt.json.xz` holds Poland's powiaty, gminy, towns and streets, which the home address is chosen from.

**Source:** GUS, rejestr TERYT, stan na 2026-12-02, the day it was downloaded. TERC and SIMC are as of 2026-01-01, ULIC
as of 2026-12-01. Downloaded from eTERYT (Baza TERYT, Pobieranie, Pliki pełne):
https://eteryt.stat.gov.pl/eTeryt/rejestr_teryt/udostepnianie_danych/baza_teryt/uzytkownicy_indywidualni/pobieranie/pliki_pelne.aspx

**Licence:** CC BY 4.0, by GUS's entry for the register at https://dane.gov.pl/pl/dataset/747, which asks to state when
the data was made and obtained. eTERYT itself says only that the register is public and free of charge. The credit in
the README has to stay with the data.

**What was changed:** only names are kept, without codes. Parts of a place, the dzielnice of Warszawa and the delegatury
of four other cities are merged into their town, and places of one name in one gmina are one. "ul." is left out of
street names, and so are names too long for PIT-28. `build()` in `wad/management/commands/build_teryt.py` has the rules.

## Refreshing

Once a year, after 1 January, is enough: TERC and SIMC change on that day, and a missing town or street can be typed.

1. On the page above, keep "Stan danych" at today. Download TERC (podstawowa), SIMC (podstawowa) and ULIC (adresowa).
2. Run `uv run manage.py build_teryt TERC_Urzedowy_<date>.zip SIMC_Urzedowy_<date>.zip ULIC_Adresowy_<date>.zip`. It
   writes the file and a migration that loads it.
3. Change the dates above and the one in the README's License section. Commit the file and the migration.
