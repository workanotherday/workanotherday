"""The currencies a contract and an invoice may be stated in.

A Polish seller's revenue in a foreign currency is restated in PLN at NBP's table A mid rate
(`wad.nbp`), so a currency NBP publishes no such rate for could be invoiced and never counted.
The list is the European currencies table A quotes and the US dollar, plus PLN itself, which needs
no rate.
"""

CURRENCIES = (
    ("CHF", "Swiss franc"),
    ("CZK", "Czech koruna"),
    ("DKK", "Danish krone"),
    ("EUR", "Euro"),
    ("GBP", "British pound"),
    ("HUF", "Hungarian forint"),
    ("ISK", "Icelandic krona"),
    ("NOK", "Norwegian krone"),
    ("PLN", "Polish zloty"),
    ("RON", "Romanian leu"),
    ("SEK", "Swedish krona"),
    ("TRY", "Turkish lira"),
    ("UAH", "Ukrainian hryvnia"),
    ("USD", "US dollar"),
)

CURRENCY_CODES = frozenset(code for code, _ in CURRENCIES)

# The currency each country in `wad.countries` pays in, where it is on the list above. A new
# contract starts in its buyer's. Gibraltar, the Falklands and Saint Helena are left out: their own
# pounds, GIP, FKP and SHP, are not on the list.
COUNTRY_CURRENCIES = {
    **dict.fromkeys(
        (
            "AD",
            "AT",
            "AX",
            "BE",
            "BG",
            "BL",
            "CY",
            "DE",
            "EE",
            "ES",
            "FI",
            "FR",
            "GF",
            "GP",
            "GR",
            "HR",
            "IE",
            "IT",
            "LT",
            "LU",
            "LV",
            "MC",
            "ME",
            "MF",
            "MQ",
            "MT",
            "NL",
            "PM",
            "PT",
            "RE",
            "SI",
            "SK",
            "SM",
            "TF",
            "VA",
            "XC",
            "XK",
            "XL",
            "YT",
        ),
        "EUR",
    ),
    **dict.fromkeys(("CH", "LI"), "CHF"),
    **dict.fromkeys(("GB", "GG", "GS", "IM", "JE", "XI"), "GBP"),
    **dict.fromkeys(("DK", "FO", "GL"), "DKK"),
    **dict.fromkeys(("BV", "NO", "SJ"), "NOK"),
    **dict.fromkeys(
        ("US", "PR", "EC", "SV", "PA", "AS", "BQ", "FM", "GU", "IO", "MH", "MP", "PW", "TC", "TL", "UM", "VG", "VI"),
        "USD",
    ),
    "CZ": "CZK",
    "HU": "HUF",
    "IS": "ISK",
    "PL": "PLN",
    "RO": "RON",
    "SE": "SEK",
    "TR": "TRY",
    "UA": "UAH",
}
