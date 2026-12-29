import re
from typing import NamedTuple

# Every country code JPK_EWP and FA(3) take (TKodKraju in wad/schemas/KodyKrajow_v10-0E.xsd), in the
# order a form lists them: Poland first, the rest by name.
COUNTRIES = (
    ("PL", "Poland"),
    ("AF", "Afghanistan"),
    ("AX", "Aland Islands"),
    ("AL", "Albania"),
    ("DZ", "Algeria"),
    ("AS", "American Samoa"),
    ("AD", "Andorra"),
    ("AO", "Angola"),
    ("AI", "Anguilla"),
    ("AQ", "Antarctica"),
    ("AG", "Antigua and Barbuda"),
    ("AR", "Argentina"),
    ("AM", "Armenia"),
    ("AW", "Aruba"),
    ("AU", "Australia"),
    ("AT", "Austria"),
    ("AZ", "Azerbaijan"),
    ("BS", "Bahamas"),
    ("BH", "Bahrain"),
    ("BD", "Bangladesh"),
    ("BB", "Barbados"),
    ("BY", "Belarus"),
    ("BE", "Belgium"),
    ("BZ", "Belize"),
    ("BJ", "Benin"),
    ("BM", "Bermuda"),
    ("BT", "Bhutan"),
    ("BO", "Bolivia"),
    ("BQ", "Bonaire, Sint Eustatius and Saba"),
    ("BA", "Bosnia and Herzegovina"),
    ("BW", "Botswana"),
    ("BV", "Bouvet Island"),
    ("BR", "Brazil"),
    ("IO", "British Indian Ocean Territory"),
    ("VG", "British Virgin Islands"),
    ("BN", "Brunei"),
    ("BG", "Bulgaria"),
    ("BF", "Burkina Faso"),
    ("BI", "Burundi"),
    ("CV", "Cabo Verde"),
    ("KH", "Cambodia"),
    ("CM", "Cameroon"),
    ("CA", "Canada"),
    ("KY", "Cayman Islands"),
    ("CF", "Central African Republic"),
    ("XC", "Ceuta"),
    ("TD", "Chad"),
    ("CL", "Chile"),
    ("CN", "China"),
    ("CX", "Christmas Island"),
    ("CC", "Cocos (Keeling) Islands"),
    ("CO", "Colombia"),
    ("KM", "Comoros"),
    ("CG", "Congo"),
    ("CK", "Cook Islands"),
    ("CR", "Costa Rica"),
    ("CI", "Cote d'Ivoire"),
    ("HR", "Croatia"),
    ("CU", "Cuba"),
    ("CW", "Curacao"),
    ("CY", "Cyprus"),
    ("CZ", "Czechia"),
    ("DK", "Denmark"),
    ("DJ", "Djibouti"),
    ("DM", "Dominica"),
    ("DO", "Dominican Republic"),
    ("CD", "DR Congo"),
    ("EC", "Ecuador"),
    ("EG", "Egypt"),
    ("SV", "El Salvador"),
    ("GQ", "Equatorial Guinea"),
    ("ER", "Eritrea"),
    ("EE", "Estonia"),
    ("SZ", "Eswatini"),
    ("ET", "Ethiopia"),
    ("FK", "Falkland Islands"),
    ("FO", "Faroe Islands"),
    ("FJ", "Fiji"),
    ("FI", "Finland"),
    ("FR", "France"),
    ("GF", "French Guiana"),
    ("PF", "French Polynesia"),
    ("TF", "French Southern Territories"),
    ("GA", "Gabon"),
    ("GM", "Gambia"),
    ("GE", "Georgia"),
    ("DE", "Germany"),
    ("GH", "Ghana"),
    ("GI", "Gibraltar"),
    ("GR", "Greece"),
    ("GL", "Greenland"),
    ("GD", "Grenada"),
    ("GP", "Guadeloupe"),
    ("GU", "Guam"),
    ("GT", "Guatemala"),
    ("GG", "Guernsey"),
    ("GN", "Guinea"),
    ("GW", "Guinea-Bissau"),
    ("GY", "Guyana"),
    ("HT", "Haiti"),
    ("HM", "Heard Island and McDonald Islands"),
    ("HN", "Honduras"),
    ("HK", "Hong Kong"),
    ("HU", "Hungary"),
    ("IS", "Iceland"),
    ("IN", "India"),
    ("ID", "Indonesia"),
    ("IR", "Iran"),
    ("IQ", "Iraq"),
    ("IE", "Ireland"),
    ("IM", "Isle of Man"),
    ("IL", "Israel"),
    ("IT", "Italy"),
    ("JM", "Jamaica"),
    ("JP", "Japan"),
    ("JE", "Jersey"),
    ("JO", "Jordan"),
    ("KZ", "Kazakhstan"),
    ("KE", "Kenya"),
    ("KI", "Kiribati"),
    ("XK", "Kosovo"),
    ("KW", "Kuwait"),
    ("KG", "Kyrgyzstan"),
    ("LA", "Laos"),
    ("LV", "Latvia"),
    ("LB", "Lebanon"),
    ("LS", "Lesotho"),
    ("LR", "Liberia"),
    ("LY", "Libya"),
    ("LI", "Liechtenstein"),
    ("LT", "Lithuania"),
    ("LU", "Luxembourg"),
    ("MO", "Macao"),
    ("MG", "Madagascar"),
    ("MW", "Malawi"),
    ("MY", "Malaysia"),
    ("MV", "Maldives"),
    ("ML", "Mali"),
    ("MT", "Malta"),
    ("MH", "Marshall Islands"),
    ("MQ", "Martinique"),
    ("MR", "Mauritania"),
    ("MU", "Mauritius"),
    ("YT", "Mayotte"),
    ("XL", "Melilla"),
    ("MX", "Mexico"),
    ("FM", "Micronesia"),
    ("MD", "Moldova"),
    ("MC", "Monaco"),
    ("MN", "Mongolia"),
    ("ME", "Montenegro"),
    ("MS", "Montserrat"),
    ("MA", "Morocco"),
    ("MZ", "Mozambique"),
    ("MM", "Myanmar"),
    ("NA", "Namibia"),
    ("NR", "Nauru"),
    ("NP", "Nepal"),
    ("NL", "Netherlands"),
    ("AN", "Netherlands Antilles"),
    ("NC", "New Caledonia"),
    ("NZ", "New Zealand"),
    ("NI", "Nicaragua"),
    ("NE", "Niger"),
    ("NG", "Nigeria"),
    ("NU", "Niue"),
    ("NF", "Norfolk Island"),
    ("KP", "North Korea"),
    ("MK", "North Macedonia"),
    ("XI", "Northern Ireland"),
    ("MP", "Northern Mariana Islands"),
    ("NO", "Norway"),
    ("OM", "Oman"),
    ("PK", "Pakistan"),
    ("PW", "Palau"),
    ("PS", "Palestine"),
    ("PA", "Panama"),
    ("PG", "Papua New Guinea"),
    ("PY", "Paraguay"),
    ("PE", "Peru"),
    ("PH", "Philippines"),
    ("PN", "Pitcairn"),
    ("PT", "Portugal"),
    ("PR", "Puerto Rico"),
    ("QA", "Qatar"),
    ("RE", "Reunion"),
    ("RO", "Romania"),
    ("RU", "Russia"),
    ("RW", "Rwanda"),
    ("BL", "Saint Barthelemy"),
    ("SH", "Saint Helena"),
    ("KN", "Saint Kitts and Nevis"),
    ("LC", "Saint Lucia"),
    ("MF", "Saint Martin"),
    ("PM", "Saint Pierre and Miquelon"),
    ("VC", "Saint Vincent and the Grenadines"),
    ("WS", "Samoa"),
    ("SM", "San Marino"),
    ("ST", "Sao Tome and Principe"),
    ("SA", "Saudi Arabia"),
    ("SN", "Senegal"),
    ("RS", "Serbia"),
    ("SC", "Seychelles"),
    ("SL", "Sierra Leone"),
    ("SG", "Singapore"),
    ("SX", "Sint Maarten"),
    ("SK", "Slovakia"),
    ("SI", "Slovenia"),
    ("SB", "Solomon Islands"),
    ("SO", "Somalia"),
    ("ZA", "South Africa"),
    ("GS", "South Georgia and the South Sandwich Islands"),
    ("KR", "South Korea"),
    ("SS", "South Sudan"),
    ("ES", "Spain"),
    ("LK", "Sri Lanka"),
    ("SD", "Sudan"),
    ("SR", "Suriname"),
    ("SJ", "Svalbard and Jan Mayen"),
    ("SE", "Sweden"),
    ("CH", "Switzerland"),
    ("SY", "Syria"),
    ("TW", "Taiwan"),
    ("TJ", "Tajikistan"),
    ("TZ", "Tanzania"),
    ("TH", "Thailand"),
    ("TL", "Timor-Leste"),
    ("TG", "Togo"),
    ("TK", "Tokelau"),
    ("TO", "Tonga"),
    ("TT", "Trinidad and Tobago"),
    ("TN", "Tunisia"),
    ("TR", "Turkiye"),
    ("TM", "Turkmenistan"),
    ("TC", "Turks and Caicos Islands"),
    ("TV", "Tuvalu"),
    ("UG", "Uganda"),
    ("UA", "Ukraine"),
    ("AE", "United Arab Emirates"),
    ("GB", "United Kingdom"),
    ("US", "United States"),
    ("UM", "United States Minor Outlying Islands"),
    ("UY", "Uruguay"),
    ("VI", "US Virgin Islands"),
    ("UZ", "Uzbekistan"),
    ("VU", "Vanuatu"),
    ("VA", "Vatican City"),
    ("VE", "Venezuela"),
    ("VN", "Vietnam"),
    ("WF", "Wallis and Futuna"),
    ("EH", "Western Sahara"),
    ("YE", "Yemen"),
    ("ZM", "Zambia"),
    ("ZW", "Zimbabwe"),
)

COUNTRY_NAMES = dict(COUNTRIES)


def country_name(code: str) -> str:
    """What a document calls the country a party is established in.

    The code is what the invoice asserts and what is sent as structured data; this is how it
    reads on the face of the document. A code not in the list comes back as itself, because
    it is still what the invoice says, and nothing is served by printing nothing instead.
    """
    if not code:
        return ""

    return COUNTRY_NAMES.get(code.upper(), code)


# The United Kingdom and Northern Ireland, whose codes British VAT numbers are written with.
BRITISH_CODES = ("GB", "XI")

# Member states of the European Union. A sale to a business in one of these is reported
# differently from a sale to a business outside it, so invoicing needs to tell them apart.
EU_COUNTRY_CODES = frozenset(
    {
        "AT",
        "BE",
        "BG",
        "CY",
        "CZ",
        "DE",
        "DK",
        "EE",
        "ES",
        "FI",
        "FR",
        "GR",
        "HR",
        "HU",
        "IE",
        "IT",
        "LT",
        "LU",
        "LV",
        "MT",
        "NL",
        "PL",
        "PT",
        "RO",
        "SE",
        "SI",
        "SK",
    }
)

# The prefix a member state's VAT numbers are written with, which is its country code but for
# Greece's: VIES and FA(3)'s list of member states both have Greece as EL.
VAT_PREFIXES = {"GR": "EL"}

# A French VAT number's key, before its nine-digit SIREN, may be two letters, FR among them, so
# FR in front of one is its prefix only where the whole comes to the 13 characters that makes.
FRENCH_PREFIXED_LENGTH = 13

# What a VAT number is written with but does not consist of: everything but letters, digits and
# the + and * FA(3) allows in one, as an Irish number has.
VAT_FORMATTING = re.compile(r"[^0-9A-Za-z*+]")


def vat_prefix(country: str) -> str:
    """The prefix VAT numbers of a member state are written with."""
    return VAT_PREFIXES.get(country, country)


def eu_vat_number(country: str, number: str) -> str:
    """A VAT number of a business in an EU member state, written in full with its prefix."""
    return f"{vat_prefix(country)}{bare_vat_number(country, number)}"


def bare_vat_number(country: str, number: str) -> str:
    """A member state's VAT number without its prefix, however it was typed.

    The buyer's form asks for it without one, and does not refuse it with one, so a number
    stored either way is taken. Greece's is taken off as GR, its country code, as well as EL.
    Spacing and punctuation go too, which no VAT number has: what is left is what FA(3) takes.
    """
    number = VAT_FORMATTING.sub("", number)
    if country == "FR" and len(number) != FRENCH_PREFIXED_LENGTH:
        return number

    for prefix in (vat_prefix(country), country):
        if number.upper().startswith(prefix):
            return number[len(prefix) :]

    return number


class VatNumberFormat(NamedTuple):
    """How a member state's VAT numbers are built, without their prefix, and how to say so."""

    pattern: re.Pattern[str]
    described: str


def _format(pattern: str, described: str) -> VatNumberFormat:
    return VatNumberFormat(re.compile(pattern, re.ASCII), described)


# The structure of each member state's VAT numbers but Poland's, after the prefix, as the European
# Commission gives it in the VIES FAQ, question 11 (https://ec.europa.eu/taxation_customs/vies/#/faq,
# read 2026-12-01). By country code, Greece's as GR. The Commission writes 9 for a digit, L for a
# letter, X for a letter or a digit, and S for a letter, a digit, "+" or "*". Its notes: an Austrian
# number starts with U; a Spanish one starts or ends with a letter, not both digits. Denmark's
# four blocks of two digits are written here without their spaces, which a number is stored
# without (`bare_vat_number`).
VAT_NUMBER_FORMATS = {
    "AT": _format(r"U\d{8}", "U followed by 8 digits"),
    "BE": _format(r"[01]\d{9}", "10 digits, starting with 0 or 1"),
    "BG": _format(r"\d{9,10}", "9 or 10 digits"),
    "CY": _format(r"\d{8}[A-Z]", "8 digits followed by a letter"),
    "CZ": _format(r"\d{8,10}", "8, 9 or 10 digits"),
    "DE": _format(r"\d{9}", "9 digits"),
    "DK": _format(r"\d{8}", "8 digits"),
    "EE": _format(r"\d{9}", "9 digits"),
    "ES": _format(r"[A-Z]\d{7}[0-9A-Z]|\d{8}[A-Z]", "9 characters, starting or ending with a letter"),
    "FI": _format(r"\d{8}", "8 digits"),
    "FR": _format(r"[0-9A-Z]{2}\d{9}", "2 letters or digits, then 9 digits"),
    "GR": _format(r"\d{9}", "9 digits"),
    "HR": _format(r"\d{11}", "11 digits"),
    "HU": _format(r"\d{8}", "8 digits"),
    "IE": _format(r"\d[0-9A-Z+*]\d{5}[A-Z]|\d{7}[A-Z]{2}", "8 or 9 characters, such as 1234567WA"),
    "IT": _format(r"\d{11}", "11 digits"),
    "LT": _format(r"\d{9}|\d{12}", "9 or 12 digits"),
    "LU": _format(r"\d{8}", "8 digits"),
    "LV": _format(r"\d{11}", "11 digits"),
    "MT": _format(r"\d{8}", "8 digits"),
    "NL": _format(r"[0-9A-Z+*]{12}", "12 characters, such as 123456789B01"),
    "PT": _format(r"\d{9}", "9 digits"),
    "RO": _format(r"\d{2,10}", "2 to 10 digits"),
    "SE": _format(r"\d{12}", "12 digits"),
    "SI": _format(r"\d{8}", "8 digits"),
    "SK": _format(r"\d{10}", "10 digits"),
}


# How the VAT numbers of a member state begin after the prefix, where not with a digit: Austria's with
# U, Spain's with a letter or a digit, France's with a key of two letters or digits. The U, the letter
# and the key may be missing, as a mistyped number can lack them.
VAT_NUMBER_BEGINNINGS = {"AT": r"U?\d", "ES": r"[A-Z]?\d", "FR": r"[0-9A-Z]{0,2}\d"}


def is_prefixed_vat_number(number: str) -> bool:
    """Whether a tax number typed with no country is meant as a VAT number of a member state other
    than Poland: its prefix, Greece's as GR too, then a beginning as that state's numbers have, however
    it is spaced. The rest is not checked, so that a number a digit short or too long is one too. A
    German register number, HRB 12345, is not Croatian: those begin with a digit."""
    typed = VAT_FORMATTING.sub("", number).upper()

    return any(
        re.match(prefix + VAT_NUMBER_BEGINNINGS.get(country, r"\d"), typed)
        for country in VAT_NUMBER_FORMATS
        for prefix in (vat_prefix(country), country)
    )


def vat_number_refusal(country: str, number: str, *, of: str = "buyer") -> str:
    """Why a number is not a VAT number of a business in this member state, or nothing where it
    has the structure the Commission gives for one. Taken without its prefix, spacing and
    punctuation, in capitals, as the VAT-UE states it (`bare_vat_number`). `of` is whose number it
    is, a buyer's or a supplier's.

    A Dutch number that starts with another member state's prefix, the rest of it one of that
    state's, is refused too: the structure alone would take a Belgian number typed for a Dutch
    buyer, and a Dutch number starts with a digit. A French one is not: its two-character key may
    be any two letters, DE or PT among them, before the nine digits of a SIREN.
    """
    bare = bare_vat_number(country, number).upper()
    if not VAT_NUMBER_FORMATS[country].pattern.fullmatch(bare):
        return f"Enter a valid VAT number: {VAT_NUMBER_FORMATS[country].described}."

    if country != "NL":
        return ""

    for other, built in VAT_NUMBER_FORMATS.items():
        prefix = vat_prefix(other)
        if other != country and bare.startswith(prefix) and built.pattern.fullmatch(bare[len(prefix) :]):
            return f"Enter a Dutch VAT number, or change the {of}'s country."

    return ""
