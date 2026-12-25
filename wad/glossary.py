"""What the Polish words and letters on these pages stand for.

A glossary rather than a translation. The Polish column is the thing's own name, because that is
what a bank's form, a ZUS wizard and the Ministry's own pages call it, and an English rendering
of it is findable nowhere; the sentence after it says what the thing is.

The order inside a section is the order the terms are met in rather than the alphabet, as two that
belong together read better side by side.

The glossary is a page of its own, /glossary/, and the guide's chapters mark each term
where a section first uses it (wad/guide), showing its English name, its Polish name and its
entry. A chapter writes a Polish term inflected as the sentence needs it, so an entry lists the
forms to find it by beside the term itself.
"""

import re
import unicodedata
from typing import Final, NamedTuple


def anchor_for(text: str) -> str:
    """The id a term or a section is linked to by: its words in plain lowercase letters, hyphenated.

    Ł is the one Polish letter that is not a Latin letter with a mark added, so it alone is
    spelled out before the marks are dropped.
    """
    text = text.replace("ł", "l").replace("Ł", "L")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()

    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class Term(NamedTuple):
    """One entry: what is written, what it is short for, what it is, and what to call it in English.

    `forms` are the other ways a chapter writes the term (an inflection, ZUS before a form's
    letters), each matched as the term is: as written when it has a capital past its first
    letter (an acronym, a name), in any case otherwise.
    """

    term: str
    polish: str
    meaning: str
    english: str
    forms: tuple[str, ...] = ()

    @property
    def anchor(self) -> str:
        return anchor_for(self.term)

    @property
    def written(self) -> tuple[str, ...]:
        """Every way the term is written: its own name, or names, and its other forms."""
        return (*self.term.split(", "), *self.forms)


class Section(NamedTuple):
    """A band of the glossary, and why its terms belong together."""

    title: str
    terms: tuple[Term, ...]


SECTIONS: Final = (
    Section(
        "The business",
        (
            Term(
                "JDG",
                "Jednoosobowa działalność gospodarcza",
                "A sole trader's business. It is not a separate legal person: the business is "
                "you, and its tax and its contributions are yours.",
                english="Sole proprietorship",
            ),
            Term(
                "CEIDG",
                "Centralna Ewidencja i Informacja o Działalności Gospodarczej",
                "The public register of sole traders. Opening a business, suspending it, "
                "changing its details and closing it all happen there, and the tax office and "
                "ZUS read the entry rather than asking you.",
                english="Business register",
            ),
            Term(
                "CEIDG-1",
                "Wniosek o wpis do Centralnej Ewidencji i Informacji o Działalności Gospodarczej",
                "The application to open, change or close a business in CEIDG. Opening one, it also asks "
                "for a NIP and a REGON, and registers the business with ZUS.",
                english="Business registration application",
            ),
            Term(
                "NIP",
                "Numer Identyfikacji Podatkowej",
                "The ten-digit tax number. It identifies the taxpayer on an invoice, on a tax "
                "transfer, and in every file sent to the Ministry.",
                english="Tax number",
            ),
            Term(
                "REGON",
                "Rejestr Gospodarki Narodowej",
                "The statistical register, and the number issued from it alongside the CEIDG "
                "entry. Every DRA states it.",
                english="Statistical number",
            ),
            Term(
                "PESEL",
                "Powszechny Elektroniczny System Ewidencji Ludności",
                "The personal identity number. It stands in for the NIP wherever a filing "
                "identifies a natural person rather than a business.",
                english="Personal ID number",
            ),
            Term(
                "PKD",
                "Polska Klasyfikacja Działalności",
                "The activity codes a CEIDG entry carries. They say what the business does. "
                "They do not decide the ryczałt rate.",
                english="Activity code",
            ),
            Term(
                "PKWiU",
                "Polska Klasyfikacja Wyrobów i Usług",
                "The classification of a single service. This is what the ryczałt rate follows, "
                "service by service, which is how one business can invoice at two rates.",
                english="Service classification",
            ),
            Term(
                "US",
                "Urząd Skarbowy",
                "The tax office. Which one is yours follows your address, and its four-digit "
                "code is one of the things JPK_EWP names you by.",
                english="Tax office",
            ),
            Term(
                "Województwo",
                "",
                "The largest tier of local government. Poland has 16. Your tax office is one of those in yours.",
                english="Province",
            ),
            Term(
                "Powiat",
                "",
                "The tier of local government below the województwo. Most large cities are a powiat of their own.",
                english="County",
            ),
            Term(
                "Gmina",
                "",
                "The smallest tier of local government, within a powiat. In a city that is its own powiat, "
                "the gmina is the city too.",
                english="Municipality",
            ),
            Term(
                "Urząd wojewódzki",
                "",
                "The province's government office. It decides on foreigners' residence permits.",
                english="Province office",
            ),
            Term(
                "Karta Polaka",
                "",
                "A document for foreigners of Polish origin. It lets them run a JDG on the same terms as a "
                "Polish citizen.",
                english="Card of the Pole",
            ),
            Term(
                "KAS",
                "Krajowa Administracja Skarbowa",
                "The revenue administration as a whole: the tax offices, and the Ministry's systems behind them.",
                english="National Revenue Administration",
            ),
            Term(
                "Krajowa Informacja Skarbowa",
                "",
                "The revenue administration's information service, which answers questions about tax.",
                english="National Tax Information",
            ),
            Term(
                "GUS",
                "Główny Urząd Statystyczny",
                "The statistics office. Its Prezes announces the average wage every January, and "
                "the health contribution's three bands are percentages of that one figure.",
                english="Statistics Poland",
            ),
            Term(
                "e-Doręczenia",
                "",
                "A letter sent to an e-Doręczenia address has the same legal effect as a registered "
                "letter with proof of receipt. To send one, you need your own address there.",
                english="Electronic registered mail",
            ),
        ),
    ),
    Section(
        "Income tax",
        (
            Term(
                "PIT",
                "Podatek dochodowy od osób fizycznych",
                "Personal income tax.",
                english="Personal income tax",
            ),
            Term(
                "PIT-28",
                "Zeznanie o wysokości uzyskanego przychodu, wysokości dokonanych odliczeń "
                "i należnego ryczałtu od przychodów ewidencjonowanych",
                "The annual return for ryczałt, filed between 15 February and 30 April. Sent from "
                "here or filed in e-Urząd Skarbowy.",
                english="Annual ryczałt return",
            ),
            Term(
                "OPP",
                "Organizacja pożytku publicznego",
                "A charity your PIT-28 can give 1.5% of your tax to, identified by its KRS number.",
                english="Public benefit organisation",
            ),
            Term(
                "KRS",
                "Krajowy Rejestr Sądowy",
                "The register of companies, foundations and associations. An OPP is identified by "
                "its KRS number. Sole traders are in CEIDG instead.",
                english="National Court Register",
            ),
            Term(
                "Ryczałt",
                "Ryczałt od przychodów ewidencjonowanych",
                "Tax on revenue rather than on profit. A rate fixed by what the service is "
                "applies to everything invoiced and no costs come off; contributions paid do, "
                "under art. 11.",
                english="Flat-rate tax on revenue",
                forms=("ryczałtu",),
            ),
            Term(
                "Różnica kursowa",
                "",
                "FX (foreign exchange) difference: what an amount in another currency gains or loses in złote "
                "between the day it was booked and the day the money moved, each at NBP's rate the "
                "working day before (art. 24c of the PIT act). On ryczałt a gain is przychód and a "
                "loss reduces it. Selling currency received gives one of its own, on own funds.",
                english="FX difference",
                forms=("różnice kursowe", "różnic kursowych", "różnicy kursowej", "FX difference", "FX differences"),
            ),
            Term(
                "Przychód",
                "",
                "Revenue: what was invoiced, before anything is taken off it. Ryczałt is charged on this.",
                english="Revenue",
                forms=("przychodu",),
            ),
            Term(
                "Odliczenia",
                "",
                "What comes off przychód before ryczałt is worked out: the składki społeczne you paid "
                "and half the składka zdrowotna you paid. FP and FS don't come off.",
                english="Deductions",
            ),
            Term(
                "Podstawa",
                "Podstawa opodatkowania, podstawa wymiaru składek",
                "The amount a tax or a contribution is a percentage of. For ryczałt, przychód less "
                "odliczenia, rounded to whole złote. For the składki społeczne, none on ulga na start, "
                "30% of the minimum wage on preferencyjne składki and 60% of the forecast average wage "
                "on pełne składki. For the składka zdrowotna on ryczałt, one of three set by the year's "
                "przychód.",
                english="Base",
                forms=("podstawy", "podstawę", "podstawa opodatkowania", "podstawa wymiaru"),
            ),
            Term(
                "Dochód",
                "",
                "Income: revenue less the costs of earning it. What the tax scale and podatek "
                "liniowy are charged on, and what ryczałt never works out at all.",
                english="Income",
                forms=("dochodu",),
            ),
            Term(
                "Skala podatkowa",
                "",
                "The progressive scale, in 2026: 12% of dochód up to 120 000 zł a year and 32% above it, after "
                "a tax-free amount of 30 000 zł. One of the three ways a sole trader is taxed, beside "
                "podatek liniowy and ryczałt.",
                english="Progressive tax scale",
                forms=("skala", "skali podatkowej"),
            ),
            Term(
                "Podatek liniowy",
                "",
                "A flat 19% of dochód, with no tax-free amount. The third way, beside the skala podatkowa and ryczałt.",
                english="Flat tax",
                forms=("liniowy",),
            ),
            Term(
                "Ewidencja przychodów",
                "",
                "The revenue register ryczałt requires: every revenue entry for the year in date "
                "order, written up by the 20th of the month after the one it belongs to.",
                english="Revenue register",
                forms=("ewidencji przychodów",),
            ),
            Term(
                "Data uzyskania przychodu",
                "",
                "The day przychód arises, which sets its month. Usually the day you deliver the work, "
                "or the invoice or payment date if earlier. For work billed by period, the period's "
                "last day. A korekta of a mistake keeps the revenue date of the invoice it corrects; one "
                "for a later event, such as a discount, takes the day it is issued.",
                english="Revenue date",
            ),
            Term(
                "Środek trwały",
                "",
                "Something a business owns and expects to use for more than a year, such as a laptop or a car "
                "(art. 22a of the PIT act). JPK_V7M states the VAT on these apart from the rest.",
                english="Fixed asset",
                forms=("środki trwałe",),
            ),
            Term(
                "Wykaz środków trwałych",
                "Wykaz środków trwałych oraz wartości niematerialnych i prawnych",
                "The register of fixed assets and intangibles, kept beside the ewidencja "
                "przychodów and empty until the business owns something it depreciates.",
                english="Fixed-asset register",
            ),
        ),
    ),
    Section(
        "Paying the tax",
        (
            Term(
                "Ordynacja podatkowa",
                "",
                "The Tax Ordinance: the rules every tax shares, such as deadlines, rounding, when a "
                "payment counts as made, and how long records are kept.",
                english="Tax Ordinance",
                forms=("Ordynacji podatkowej",),
            ),
            Term(
                "Mikrorachunek podatkowy",
                "",
                "Your own account number at the tax office, computed from the NIP. PIT, CIT and "
                "VAT are all paid to it.",
                english="Personal tax account",
                forms=("mikrorachunek",),
            ),
            Term(
                "Przelew podatkowy",
                "",
                "An ordinary transfer to the mikrorachunek whose title carries three code words "
                "in a fixed order. If your bank has no tax transfer form, type them into the "
                "title of an ordinary transfer.",
                english="Tax transfer",
            ),
            Term(
                "TI",
                "Typ identyfikatora",
                "The first code word, followed by the identifier itself - N for a NIP.",
                english="Identifier type",
            ),
            Term(
                "OKR",
                "Okres",
                "The period the payment is for: two digits of year, a type letter, then the "
                "number. 26M09 is September 2026 - the month the tax is for, not the month the "
                "transfer is made in.",
                english="Period",
            ),
            Term(
                "SFP",
                "Symbol formularza lub płatności",
                "The third code word, which carries the symbol below.",
                english="Form or payment symbol",
            ),
            Term(
                "PPE",
                "",
                "The symbol for ryczałt od przychodów ewidencjonowanych. A symbol płatności "
                "rather than a form symbol, a monthly ryczałt payment settling no filing.",
                english="Payment symbol for ryczałt",
            ),
        ),
    ),
    Section(
        "Filing",
        (
            Term(
                "JPK",
                "Jednolity Plik Kontrolny",
                "The Ministry's XML files: books and records rendered to a published schema and "
                "sent in, rather than kept until an inspection asks for them.",
                english="Standard audit file",
            ),
            Term(
                "JPK_EWP",
                "Jednolity Plik Kontrolny - Ewidencja Przychodów",
                "The ewidencja przychodów as XML, filed once a year by the PIT-28 deadline, "
                "separately from the return.",
                english="Revenue register file",
            ),
            Term(
                "JPK_ST",
                "Jednolity Plik Kontrolny - Środki Trwałe",
                "The wykaz środków trwałych as XML, filed alongside JPK_EWP. Not required for 2026-2028.",
                english="Fixed-asset register file",
            ),
            Term(
                "JPK_PD",
                "Jednolity Plik Kontrolny - Podatki Dochodowe",
                "The Ministry's name for the income-tax family as a whole, and the page its "
                "schemas and the gateway specification are published on.",
                english="Income-tax audit files",
            ),
            Term(
                "JPK_V7M, JPK_V7K",
                "Jednolity Plik Kontrolny - ewidencja VAT z deklaracją",
                "An active VAT payer's records and VAT return in one file, sent for every month, even with "
                "nothing to report. In a JPK_V7K the return covers a quarter, and goes with its last month. "
                "A seller zwolniony from VAT files neither.",
                english="VAT records and return",
                # As a transfer's symbol writes it.
                forms=("JPK-V7M",),
            ),
            Term(
                "GTU",
                "Grupa towarów i usług",
                "A code that marks sales of certain goods and services in a JPK_V7M. GTU_12 marks services "
                "such as consulting, management, legal, accounting, marketing and training.",
                english="Group of goods and services",
                forms=("GTU_12",),
            ),
            Term(
                "UPO",
                "Urzędowe Poświadczenie Odbioru",
                "The receipt returned once a filing has been processed. It is the proof of filing.",
                english="Official receipt",
            ),
            Term(
                "Korekta",
                "",
                "A return or file that corrects one already filed for the same period. A faktura "
                "korygująca corrects an invoice already issued.",
                english="Correction",
                forms=("korekty", "faktura korygująca"),
            ),
            Term(
                "Dane autoryzujące",
                "",
                "What signs a JPK_EWP, a JPK_V7M, a PIT-28 or a VAT-UE in place of a qualified signature: "
                "NIP or PESEL, first name, last name, date of birth, and the przychód from your PIT return for "
                "the year two years before the year you send it, or 0 if you filed none.",
                english="Authorising data",
            ),
            Term(
                "Pouczenia",
                "",
                "The notices at the end of a tax return: what follows if its tax is not paid, and the "
                "liability for false statements. Producing a PIT-28 accepts them.",
                english="Notices",
            ),
            Term(
                "Profil Zaufany",
                "",
                "The free government identity that signs filings in e-Urząd Skarbowy and eZUS "
                "where no qualified signature is held.",
                english="Government e-ID",
            ),
            Term(
                "Punkt potwierdzający",
                "",
                "An office that checks an identity document and confirms a Profil Zaufany.",
                english="Confirmation point",
            ),
            Term(
                "e-Urząd Skarbowy",
                "",
                "The Ministry's taxpayer portal. You can file a PIT-28 there, in Twój e-PIT.",
                english="Online tax office",
            ),
            Term(
                "Twój e-PIT",
                "",
                "The service in e-Urząd Skarbowy that prepares a PIT return from what KAS already "
                "knows. On PIT-28 it fills in your details and the ryczałt you paid; the przychód, "
                "the składki and the reliefs go in by hand.",
                english="Pre-filled tax return",
            ),
            Term(
                "Klient JPK_WEB",
                "",
                "The Ministry's own browser tool for sending a JPK file, signed with Profil "
                "Zaufany or a qualified signature. The UPO it returns is the same proof as any "
                "other.",
                english="JPK web client",
            ),
            Term(
                "e-Deklaracje",
                "",
                "The Ministry's gateway for tax returns sent from software. A PIT-28 sent from Work "
                "Another Day goes through it, and its UPO comes back from it.",
                english="Tax return gateway",
            ),
        ),
    ),
    Section(
        "Invoicing",
        (
            Term(
                "KSeF",
                "Krajowy System e-Faktur",
                "The national e-invoicing system. An invoice counts as issued on the day it is "
                "sent to KSeF, which gives it a KSeF number.",
                english="National e-Invoicing System",
            ),
            Term(
                "Aplikacja Podatnika KSeF",
                "",
                "KSeF's own web application: the invoices sent and received, permissions, and the "
                "tokens that let software send and read invoices under your NIP. Logged in to with Profil "
                "Zaufany, a qualified signature or a bank's login.",
                english="KSeF taxpayer application",
                forms=("Aplikacja Podatnika", "Aplikacji Podatnika KSeF"),
            ),
            Term(
                "FA(3)",
                "Struktura faktury ustrukturyzowanej",
                "The XML schema a KSeF invoice is written in, third version.",
                english="E-invoice schema",
            ),
            Term(
                "NBP",
                "Narodowy Bank Polski",
                "The central bank. Its tabela A rate for the last working day before the day the "
                "revenue arose is what restates a foreign-currency invoice in złote.",
                english="National Bank of Poland",
            ),
            Term(
                "VIES",
                "VAT Information Exchange System",
                "The EU's online check of VAT numbers. A VAT-UE can list a buyer only if their VAT "
                "number is valid in VIES.",
                english="EU VAT number check",
            ),
            Term(
                "NRB",
                "Numer Rachunku Bankowego",
                "The 26-digit Polish account number. An IBAN is the same number with PL in front of it.",
                english="Polish bank account number",
            ),
            Term(
                "VAT",
                "Podatek od towarów i usług",
                "Value added tax.",
                english="Value added tax",
            ),
            Term(
                "Odwrotne obciążenie",
                "",
                "Reverse charge: the buyer, not the seller, accounts for the VAT. An invoice for a "
                "service taxed in the buyer's country says so in these words (art. 106e ust. 1 pkt 18 "
                "of the VAT act).",
                english="Reverse charge",
            ),
            Term(
                "Zwolnienie podmiotowe",
                "",
                "The small-business VAT exemption, up to a turnover threshold. A zwolniony "
                "seller charges no VAT, files no VAT return, and states zwolnienie z VAT and its "
                "basis on an invoice to a client in Poland.",
                english="Small-business VAT exemption",
                forms=("zwolnienie z VAT",),
            ),
            Term(
                "Stawka podstawowa",
                "",
                "The standard VAT rate, 23%. It applies to every service in Poland that has no lower rate "
                "and is not exempt.",
                english="Standard VAT rate",
            ),
            Term(
                "Czynny podatnik VAT",
                "",
                "A business registered for VAT and not using an exemption. It files a JPK_V7M or a "
                "JPK_V7K, and can deduct the VAT on its purchases.",
                english="Active VAT payer",
                forms=("czynny podatnik VAT",),
            ),
            Term(
                "Import usług",
                "",
                "A service a business in Poland buys from a supplier abroad and owes the Polish VAT on itself.",
                english="Import of services",
                forms=("importu usług",),
            ),
            Term(
                "Odliczenie VAT",
                "",
                "Taking the VAT on what a business buys off the VAT it owes. Only an active VAT payer can.",
                english="VAT deduction",
            ),
            Term(
                "Podatek naliczony",
                "",
                "The VAT on what a business buys: charged by a supplier in Poland, or owed by the business itself on "
                "a service from abroad. An active VAT payer deducts it from the VAT it owes on its sales.",
                english="Input VAT",
                forms=("podatku naliczonego",),
            ),
            Term(
                "VAT-R",
                "Zgłoszenie rejestracyjne w zakresie podatku od towarów i usług",
                "The form a business registers for VAT on, and the same form it registers for "
                "intra-EU transactions on.",
                english="VAT registration",
            ),
            Term(
                "VAT-UE",
                "Informacja podsumowująca",
                "The monthly list of services to businesses in other EU countries, with one row per "
                "buyer's VAT number. It is due by the 25th of the next month, even from a VAT-exempt "
                "seller. Goods supplied and bought within the EU go on it too.",
                english="EU sales list",
            ),
            Term(
                "VAT-UEK",
                "Korekta informacji podsumowującej",
                "The correction of a filed VAT-UE, listing only the rows that changed, each as "
                "filed and as it should be.",
                english="Corrected EU sales list",
            ),
            Term(
                "VAT-9M",
                "",
                "The return a VAT-exempt business files for a month in which it had to account "
                "for VAT itself on a service bought from abroad.",
                english="VAT return on services bought abroad",
            ),
        ),
    ),
    Section(
        "ZUS",
        (
            Term(
                "ZUS",
                "Zakład Ubezpieczeń Społecznych",
                "The social insurance institution - and, in ordinary speech, the contributions themselves.",
                english="Social Insurance Institution",
            ),
            Term(
                "eZUS",
                "",
                "ZUS's online platform, renamed from PUE ZUS in August 2024. Every ZUS filing is made there.",
                english="ZUS's online portal",
            ),
            Term(
                "ePłatnik",
                "",
                "The part of eZUS a contribution payer files from. It has to be switched on "
                "under Ustawienia before it appears.",
                english="ZUS filing tool",
            ),
            Term(
                "DRA",
                "Deklaracja rozliczeniowa",
                "The monthly declaration of what contributions are owed, due by the 20th. A sole "
                "trader insuring nobody but themselves files it alone, except for a month of "
                "wakacje składkowe, which needs two ZUS RCA with it.",
                english="Monthly contribution declaration",
                forms=("ZUS DRA", "DRAs"),
            ),
            Term(
                "KEDU",
                "Kolekcja Elektronicznych Dokumentów Ubezpieczeniowych",
                "ZUS's XML format for its forms. A month's DRA can be downloaded here as one and "
                "loaded into ePłatnik under Dokumenty, Dokumenty ubezpieczeniowe, Import KEDU, "
                "then checked and signed as one typed in would be. You can import the DRAs for the "
                "months before your first month from a KEDU file exported from ePłatnik.",
                english="ZUS file format",
            ),
            Term(
                "ZIPA",
                "Zgłoszenie zmiany danych identyfikacyjnych płatnika składek",
                "A change to how ZUS has the payer registered. ePłatnik puts one beside an "
                "imported DRA that names the payer differently from its register; left unsent, "
                "it changes nothing.",
                english="Change of payer details",
                forms=("ZUS ZIPA",),
            ),
            Term(
                "Nazwa skrócona",
                "",
                "The short name ZUS holds a payer under, which every DRA states. It need not be "
                "the trading name, and eZUS's Dane płatnika shows it.",
                english="Short name",
                forms=("nazwę skróconą",),
            ),
            Term(
                "Dane płatnika",
                "",
                "Where eZUS shows how ZUS has the payer registered: names, identifiers and the nazwa "
                "skrócona. A DRA has to name the payer the same way, or ePłatnik puts a ZIPA beside "
                "it.",
                english="Payer details",
            ),
            Term(
                "RCA",
                "Imienny raport miesięczny o należnych składkach i wypłaconych świadczeniach",
                "The per-person report that goes with a DRA where there are insured people to "
                "name. A solo payer files one only for a month of wakacje składkowe, which needs "
                "two of them.",
                english="Monthly report per insured person",
                forms=("ZUS RCA",),
            ),
            Term(
                "RSA",
                "Imienny raport miesięczny o wypłaconych świadczeniach i przerwach w opłacaniu składek",
                "The per-person report of benefits paid out and of breaks in contributions.",
                english="Report of benefits and breaks",
                forms=("ZUS RSA",),
            ),
            Term(
                "ZUA",
                "Zgłoszenie do ubezpieczeń, zgłoszenie zmiany danych osoby ubezpieczonej",
                "Registers a person for social and health insurance.",
                english="Insurance registration",
                forms=("ZUS ZUA",),
            ),
            Term(
                "ZZA",
                "Zgłoszenie do ubezpieczenia zdrowotnego, zgłoszenie zmiany danych",
                "Registers for health insurance alone, where no social contributions are owed: "
                "under ulga na start, or beside a job or a pension that insures you.",
                english="Health insurance registration",
                forms=("ZUS ZZA",),
            ),
            Term(
                "ZWUA",
                "Wyrejestrowanie z ubezpieczeń",
                "Deregisters. A change of kod tytułu ubezpieczenia is a ZWUA off the old code and "
                "a ZUA or ZZA onto the new, both bearing the same date so that no day of cover is lost.",
                english="Insurance deregistration",
                forms=("ZUS ZWUA",),
            ),
            Term(
                "ZCNA",
                "Zgłoszenie danych o członkach rodziny dla celów ubezpieczenia zdrowotnego",
                "Registers family members for health cover, within 7 days.",
                english="Family health cover registration",
                forms=("ZUS ZCNA",),
            ),
            Term(
                "RWS",
                "Wniosek o zwolnienie z obowiązku opłacenia składek za wskazany miesiąc",
                "The wakacje składkowe application. Electronic only, and it has to go in during "
                "the month before the month claimed; filed at any other time it is not "
                "considered.",
                english="Contribution holiday application",
            ),
            Term(
                "RZS-R",
                "",
                "The application for a refund of a health contribution overpaid in 2026 or before, "
                "which eZUS builds itself out of the annual settlement. It has to be claimed by 1 June; "
                "unclaimed, the money is credited against future contributions rather than lost. From "
                "the settlement of 2027, a refund needs no claim.",
                english="Health contribution refund claim",
            ),
            Term(
                "NRS",
                "Numer rachunku składkowego",
                "Your own ZUS account number. One transfer covers the whole DRA, titled składki "
                "with no period and no split between contributions: ZUS allocates it from the "
                "last declaration, arrears before current months.",
                english="Personal ZUS account number",
            ),
            Term(
                "Kod tytułu ubezpieczenia",
                "",
                "Six digits saying on what footing a person is insured. A sole trader's are "
                "05 40 00 under ulga na start, 05 70 00 on preferencyjne składki and 05 10 00 on "
                "full contributions. The fifth digit is 1 with an emerytura and 2 with a renta. A month of "
                "wakacje składkowe is 05 74 00 on preferencyjne "
                "składki and 05 14 00 on full contributions.",
                english="Insurance title code",
                forms=("kod tytułu",),
            ),
        ),
    ),
    Section(
        "The contributions themselves",
        (
            Term(
                "Składki",
                "",
                "In ordinary speech, everything paid to ZUS for a month: the składki społeczne, FP "
                "and FS, and the składka zdrowotna, all in one transfer.",
                english="Contributions",
                forms=("składek",),
            ),
            Term(
                "Składki społeczne",
                "Składki na ubezpieczenia społeczne",
                "The social insurance contributions: emerytalne, rentowe, wypadkowe and, if elected, "
                "chorobowe. The składka zdrowotna is not one of them, and FP and FS are funds paid "
                "beside them.",
                english="Social contributions",
                forms=("składek społecznych", "społeczne", "społ."),
            ),
            Term(
                "Emerytalne",
                "Składka na ubezpieczenie emerytalne",
                "Pension, 19.52% of the base.",
                english="Pension contribution",
            ),
            Term(
                "Rentowe",
                "Składki na ubezpieczenia rentowe",
                "Disability and survivors', 8.00%.",
                english="Disability contribution",
            ),
            Term(
                "Wypadkowe",
                "Składka na ubezpieczenie wypadkowe",
                "Accident. The rate follows the activity; a sole trader insuring only themselves "
                "pays the base rate of 1.67%.",
                english="Accident contribution",
            ),
            Term(
                "Stopa wypadkowa",
                "Stopa procentowa składki na ubezpieczenie wypadkowe",
                "The rate of the accident contribution. 1.67% for a payer insuring up to nine people, "
                "set for a year from 1 April; a larger payer's follows its activity and record.",
                english="Accident contribution rate",
                forms=("stopę wypadkową", "stopy wypadkowej"),
            ),
            Term(
                "Chorobowe",
                "Składka na ubezpieczenie chorobowe",
                "Sickness, 2.45%, and voluntary for a sole trader. Elected, it pays nothing for "
                "the first 90 days of cover.",
                english="Sickness contribution",
            ),
            Term(
                "FP",
                "Fundusz Pracy",
                "The Labour Fund, 1.00% of the base.",
                english="Labour Fund",
            ),
            Term(
                "FS",
                "Fundusz Solidarnościowy",
                "The Solidarity Fund, 1.45%. FP and FS are declared and paid as one 2.45% "
                "figure, and are owed only where the base reaches the minimum wage in force - "
                "which the preferential base never does - and only up to the month a woman "
                "turns 55 or a man turns 60.",
                english="Solidarity Fund",
            ),
            Term(
                "FGŚP",
                "Fundusz Gwarantowanych Świadczeń Pracowniczych",
                "An employer's contribution for employees. Nothing a sole trader insuring only themselves ever pays.",
                english="Guaranteed Employee Benefits Fund",
            ),
            Term(
                "Zdrowotna",
                "Składka na ubezpieczenie zdrowotne",
                "Health. On ryczałt it is 9% of one of three bands, chosen by revenue "
                "accumulated from the start of the year, and the whole year is worked out again "
                "in the DRA for April.",
                english="Health contribution",
                forms=("składka zdrowotna", "składki zdrowotnej", "składkę zdrowotną", "zdrowotne"),
            ),
            Term(
                "Rozliczenie składki zdrowotnej",
                "Roczne rozliczenie składki na ubezpieczenie zdrowotne",
                "The annual settlement of the health contribution. The DRA for April works out the "
                "year before again, every month at the band the year ended in, less what the monthly "
                "DRAs declared; a shortfall is due by "
                "20 May. An overpayment for 2026 is claimed on RZS-R by 1 June 2027 or goes towards later "
                "contributions. From the settlement of 2027, a refund needs no claim.",
                english="Annual health contribution settlement",
                forms=("rozliczenia składki zdrowotnej",),
            ),
        ),
    ),
    Section(
        "Reliefs",
        (
            Term(
                "Ulga na start",
                "",
                "Six months free of social contributions from the day the business starts, "
                "art. 18 Prawo przedsiębiorców. Health is still owed, and the months buy no "
                "pension.",
                english="Start-up relief",
                forms=("ulgi na start",),
            ),
            Term(
                "Preferencyjne składki",
                "",
                "The 24 months after that, on a base of 30% of the minimum wage, art. 18a ustawy "
                "o systemie ubezpieczeń społecznych. FP and FS are not owed on it.",
                english="Reduced contributions",
                forms=("preferencyjnych składek",),
            ),
            Term(
                "Pełne składki",
                "",
                "Social contributions on the full base, 60% of the average wage forecast for the "
                "year, owed once ulga na start and preferencyjne składki are over. FP and FS are owed "
                "on it.",
                english="Full contributions",
                forms=("pełnych składek",),
            ),
            Term(
                "Mały ZUS Plus",
                "",
                "A base worked out from the previous year's income, for a business that has finished ulga na "
                "start and preferencyjne składki, if its przychód the year before was at most "
                "120 000 zł. Up to 36 months in any 60.",
                english="Income-based contributions",
            ),
            Term(
                "Wakacje składkowe",
                "",
                "One month a calendar year in which the state pays the four social contributions "
                "and FP and FS. Applied for on the RWS in the month before; the health contribution "
                "is not covered, and a month that owes no social contributions does not qualify.",
                english="Contribution holiday",
                forms=("wakacji składkowych",),
            ),
            Term(
                "Zawieszenie działalności",
                "",
                "Suspension in CEIDG. A full calendar month of it owes neither social nor health contributions.",
                english="Business suspension",
            ),
        ),
    ),
)
