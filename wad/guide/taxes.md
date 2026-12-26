# Taxes

For a seller in Poland on ryczałt with **Enable taxes** on, Work Another Day:

- works out each month's ryczałt and składki;
- writes each month's DRA;
- keeps the ewidencja przychodów;
- works out the rozliczenie składki zdrowotnej;
- sends the year's PIT-28 and JPK_EWP;
- produces each month's VAT-UE, for services to businesses in other EU countries;
- works out an active VAT payer's VAT, less the VAT on purchases, and sends each month's JPK_V7M.

You pay and file the rest, and record each step on the month's or the year's page.

{{ addons taxes-intro }}

Setup and the seller's page ask for the details ZUS and the tax office need: your first and last name, date of birth,
PESEL, REGON, tax office, nazwa skrócona, ZUS account and home address.

Work Another Day works only from the invoices issued in it, the entries you add to the register and the payments you
record. Check its figures before you file or pay.

![The tax year's Overview: Next due and the months](screenshot:taxes-year)

## Dates {#dates}

| What                                                         | By                                        |
| ------------------------------------------------------------ | ----------------------------------------- |
| Ryczałt, składki and the DRA for a month                     | 20th of the next month, December included |
| [VAT-UE](#vat-ue) for a month with services to EU businesses | 25th of the next month                    |
| JPK_V7M and the VAT, for an active VAT payer                 | 25th of the next month                    |
| RWS, for wakacje składkowe                                   | During the month before the month claimed |
| ZUS ZWUA, and ZUS ZUA or ZUS ZZA, when your składki change  | Within 7 days of the change               |
| PIT-28 and JPK_EWP, and the PIT-28 payment                   | 30 April                                  |
| The difference from the rozliczenie składki zdrowotnej       | 20 May                                    |
| Correcting a month's składka zdrowotna                       | 30 June of the next year                  |
| Claiming an overpaid składka zdrowotna for 2026              | 1 June 2027                               |
{{ addons taxes-dates }}

A date on a Saturday, Sunday or public holiday moves to the next working day, except the RWS's{{ addons taxes-dates-kept }}.

## Ryczałt {#month-by-month}

The rate follows the [PKWiU](https://klasyfikacje.stat.gov.pl/pkwiu2015) of the service, not the PKD (art. 12 of the
[ryczałt act](https://eli.gov.pl/eli/DU/2025/843)), and is set on each contract. An FX difference carries the rate of the
invoice it comes from.

For some services the rate is 8.5% up to 100 000 zł a year and 12.5% on what is over it (art. 12 ust. 1 pkt 4). Choose
**8.5% / 12.5%** on the contract if you bill for:

- scientific research and development (PKWiU 72). Programming (PKWiU 62) is not one of them;
- renting out your business's assets, vehicles without a driver, containers, or intellectual property other than
  copyright works (parts of PKWiU 77);
- renting out and running your own or leased property (PKWiU 68.20.1);
- accommodation (PKWiU 55) or residential social care (PKWiU 87).

They share one limit of 100 000 zł, counted before the składki come off. An invoice that crosses it has two rows in the
register and the JPK_EWP, one at each rate, under the same number (Lp.). A correction comes off the part over the limit
first. An invoice keeps the rate it was issued at, so a new choice on the contract applies to its drafts and later
invoices. Invoices already issued at plain 8.5% don't count towards the limit. If they are for these services too, the
ryczałt worked out here can be too low: work it out yourself, and file the year's PIT-28 in e-Urząd Skarbowy.

For the months before your first month, choose the same rate for the entries you add. An uploaded JPK_EWP doesn't say
which 8.5% it means: Work Another Day takes this one if the file has rows at 12.5%, and otherwise follows your contract
or, if no contract is at 8.5%, the entries you already have for those months. If that is wrong, change the rate of those
entries, and do it again after each upload.

If the year's register holds several rates, each is charged on its own przychód. The składki come off the przychód at
each rate in proportion to it (art. 11 ust. 3): in a month, by that month's przychód, and in the PIT-28, by the year's.
A correction comes off the przychód at its invoice's rate.

If you recorded a month's ryczałt at an amount you worked out yourself, it stays as you recorded it. If the ryczałt
worked out here is higher, the month's page shows the rest to transfer.

A month's przychód is the sum of the register's entries dated in it. An FX difference is usually dated the day the
payment arrived, so a month can have an FX gain or loss before its own invoice is issued. An FX loss larger than the month's
przychód at its rate does not carry over.

A [correction](/guide/invoices/#corrections) for a later event, such as a discount, can be larger than the month's
przychód. The rest comes off the next months (art. 6 ust. 1e). What December cannot take comes off in the PIT-28.

Składki come off the month they are paid in, not the month they are for. The składki on a month's Składki card are due
on the 20th of the next month, so they usually come off that month; December's come off January, in the next year.
Składki społeczne come off in full, FP and FS don't, and half of the składka zdrowotna does (art. 11 ust. 1 and 1a). If
the składki paid in a month are more than its przychód, only as much as the przychód comes off, and the rest comes off
the next month. What December cannot take does not move to January: the PIT-28 deducts the year's składki from the
whole year's przychód, up to that przychód.

The podstawa and the tax are each rounded to whole złote (art. 63 &sect; 1 of the
[Ordynacja podatkowa](https://eli.gov.pl/eli/DU/2026/622)). The PIT-28 works out the whole year at once, so it can
differ from the monthly ryczałt added up.

![A month's Ryczałt card: przychód, odliczenia, podstawa, rate and tax](screenshot:taxes-month-ryczalt)

## Składki społeczne {#contributions}

| Period                                                                                                                  | Podstawa                                   | Kod&nbsp;tytułu                               |
| ----------------------------------------------------------------------------------------------------------------------- | ------------------------------------------ | --------------------------------------------- |
| **Ulga na start**: [6 months from the start](https://www.biznes.gov.pl/pl/portal/00285), plus the month started in part | None: składka zdrowotna only               | 05&nbsp;40&nbsp;00,&nbsp;on&nbsp;ZUS&nbsp;ZZA |
| **Preferencyjne składki**: [the next 24 months](https://www.biznes.gov.pl/pl/portal/00286), plus, without ulga na start, the month started in part | 30% of the minimum wage, without FP and FS | 05 70 00                                      |
| **Pełne składki**                                                                                                       | 60% of the forecast average wage           | 05 10 00                                      |

- Ulga na start comes from art. 18 ust. 1 of the Prawo przedsiębiorców.
- Rates: emerytalne 19.52%, rentowe 8%, wypadkowe 1.67%, chorobowe 2.45%, FP and FS 2.45%. ZUS publishes
  [this year's amounts](https://www.zus.pl/-/nowe-wysoko%C5%9Bci-sk%C5%82adek-na-ubezpieczenia-spo%C5%82eczne-w-2026-r.).
- FP and FS are not owed from the month after a woman turns 55 or a man turns 60 (art. 261 of the
  [employment act](https://eli.gov.pl/eli/DU/2026/1575)). Enter your PESEL on the seller's page, which this is worked
  out from.
- Chorobowe is voluntary. You choose it on ZUS ZUA, and it pays out after 90 days of cover.
- ZUS does not switch your insurance by itself. When a period ends, deregister from the old code on ZUS ZWUA and
  register under the new one on ZUS ZUA. Date both the day the change takes effect, and file them within 7 days. If the ZUS
  ZWUA deregistered insured family members,
  [register them again](https://www.zus.pl/portal/pomoc/wyrejestrowanie2.html) on ZUS ZCNA. The seller's page shows the
  dates. Once filed, enter the date under **ZUS registration** on the year's Overview and select **Record filing**.
- If the business started part way through a month without ulga na start, that month's podstawa is reduced in
  proportion to the days insured (art. 18 ust. 9 of the [social insurance act](https://eli.gov.pl/eli/DU/2026/1474)).
  The składka zdrowotna is due in full.

### A job or a pension beside the business {#insured-elsewhere}

Your business owes only the składka zdrowotna while you have one of these (art. 9 of the social insurance act):

- a job (umowa o pracę) paying at least the minimum wage. The pay of two part-time jobs counts together. If a job pays
  less, your business owes składki społeczne too: leave the box below unticked (ust. 1 and 1a).
- a right to an emerytura or a renta (ust. 5). A renta z tytułu niezdolności do pracy from ZUS
  [doesn't count](https://www.zus.pl/pl/pracujacy/system-ubezpieczen-spolecznych-w-polsce/zbieg-tytulow-do-ubezpieczen-spolecznych)
  until you are entitled to an emerytura (ust. 4c). A renta socjalna doesn't count.

On the seller's page, tick **Also insured through a job or a pension**. Choose which it is, and enter its first day, and
its last once you know it. If you have both a job and a pension, choose the pension.

- In a month it starts or ends in, the podstawa is reduced to the days it doesn't cover (art. 18 ust. 9).
- Ulga na start and preferencyjne składki run on meanwhile.
- When it starts, file ZUS ZWUA and then ZUS ZZA. When it ends, file ZUS ZWUA and then ZUS ZUA. The year's Overview shows
  the dates and codes.
- During ulga na start, a job needs no forms. A pension needs ZUS ZWUA and then ZUS ZZA, both when it starts and when it
  ends.
- With a job, your kod tytułu stays the same. Its fifth digit is 1 with an emerytura and 2 with a renta.
- An umowa zlecenia frees your business only in some cases, which can change from month to month (ust. 2a and 2c). Ask
  ZUS.
- If you change jobs without a break, keep the first job's first day.
- If it covers months you have already filed, correct their DRAs in ePłatnik's wizard within 7 days (art. 47 ust. 3 and
  3b). The składki społeczne you overpaid go towards later składki, unless you claim a refund (art. 24 ust. 6a). Work
  Another Day keeps the payments as you recorded them. If ZUS refunds any, see the PIT-28 under
  [Not covered](#not-covered).

## Składka zdrowotna {#health}

9% of a podstawa set by your przychód since January, less the składki społeczne paid (art. 81 ust. 2f of the
[health act](https://eli.gov.pl/eli/DU/2025/1461)):

| Przychód              | Podstawa                |
| --------------------- | ----------------------- |
| Up to 60&nbsp;000 zł  | 60% of the average wage |
| Up to 300&nbsp;000 zł | 100%                    |
| Over 300&nbsp;000 zł  | 180%                    |

The average wage is the fourth quarter's of the year before,
[published in January](https://www.zus.pl/-/informacja-w-sprawie-podstawy-wymiaru-sk%C5%82adki-oraz-kwoty-sk%C5%82adki-na-ubezpieczenie-zdrowotne-w-2026-r.);
it applies from January to December.

Once your przychód passes a threshold, you pay the higher amount from that month on.

The April DRA
[settles the year before](https://www.zus.pl/-/roczne-rozliczenie-sk%C5%82adki-zdrowotnej-dla-przedsi%C4%99biorc%C3%B3w-zwrot-nadp%C5%82aty):
the year's składka is 9% of the year's podstawa. That is the months you were insured times the share of the average
wage for the band of the year's przychód, rounded to the grosz. If you paid too little, the difference is due by
20 May. Even if your band never changed, the year can differ from what you paid by a few grosze.

If you paid too much:

- For 2026, eZUS prepares a refund claim (RZS-R). If you don't send it by 1 June 2027, the overpayment goes towards later
  składki.
- For 2027 and later, ZUS refunds more than 160 zł without a claim, if you file the April DRA on time, ZUS has the number
  of your active bank account and you have no arrears with ZUS (art. 1 pkt 25 of the
  [act of 19 November 2026](https://eli.gov.pl/eli/DU/2026/1713)). Otherwise the overpayment goes towards your arrears
  or later składki.

## Wakacje składkowe {#wakacje}

[One month a calendar year](https://www.biznes.gov.pl/pl/portal/ou710) without składki społeczne, FP and FS (art. 17a of
the social insurance act). The składka zdrowotna is still due.

- Apply on RWS in eZUS during the month before the one you want. An application made at any other time is not
  considered.
- In the month before you apply, you must have been covered by the social insurances for at least a day (art. 17a
  ust. 1 pkt 4). A month on ulga na start does not count, nor does one that
  [a job or a pension](#insured-elsewhere) covers in full. The month you claim cannot be one of these either.
  So if ulga na start ends in February, the first month you can claim is May.
- You can't apply if, this year or last year, your business has worked for a client that employed you to do the same
  work in the year the business started or the year before (art. 17a ust. 1 pkt 3).
- Chorobowe is covered only if you had it in the month you apply and the month before.
- ZUS decides within a month. If ZUS refuses, pay the month
  [as usual](https://www.zus.pl/baza-wiedzy/biezace-wyjasnienia-komorek-merytorycznych/wakacje-skladkowe-pytania-i-odpowiedzi).
- The składki the state pays count as de minimis aid, which is limited to EUR 300&nbsp;000 over any three years.
- Record the month once ZUS grants it. Its DRA needs two ZUS RCA, so [fill it in by hand](#dra-by-hand).

## Zasiłek chorobowy {#zasilek-chorobowy}

Days of zasiłek chorobowy or świadczenie rehabilitacyjne reduce the podstawa of that month's składki społeczne, FP and
FS in proportion (art. 18 ust. 10 of the [social insurance act](https://eli.gov.pl/eli/DU/2026/1474)). With 10 such days
in November, you pay for the other 20. The składka zdrowotna is still due in full.

1. If ZUS has not granted the zasiłek by the due date, file the month's DRA and pay it in full. Record the payment
   before you enter the days: it is recorded at the amount the month's page shows.
2. Once ZUS grants it, enter the days under **Zasiłek chorobowy** on the month's page. Count calendar days, weekends
   included.
3. If you have already filed the DRA, [correct it](https://www.biznes.gov.pl/pl/portal/00289) in ePłatnik's wizard within
   7 days (art. 47 ust. 3 and 3b). The month's page has the new figures.
4. The month's page also shows what you overpaid. ZUS counts it towards later składki (art. 24 ust. 6a), so the page of
   the next month you pay shows a lower amount to transfer. What that month can't take goes on to the one after it. You
   can claim a refund instead.

Składki come off your przychód as you pay them (art. 11 ust. 1 of the
[ryczałt act](https://eli.gov.pl/eli/DU/2025/843)). So the month you paid in full keeps its deduction, and less comes off
for the next payment:

- Record the next payment on its month's page as usual. If you made it on the day you entered the days or later, it
  counts as the lower amount. If you made it earlier, it counts in full, and the month after shows the lower amount.
- Before you change the days, record the payments you have already made.
- If you entered the days before you recorded the full payment, set them to 0, record the payment and enter them again.
- If you lower the days or raise the month's składka zdrowotna once the overpayment has come off a payment, ZUS is owed
  the difference. Work Another Day doesn't add it to your next transfer.
- Work Another Day takes an overpayment only off the same kind of składki. If you no longer owe them, for example because
  you started a job, ask ZUS what to transfer, or claim a refund.
- If ZUS refunds the overpayment, you add it to your przychód in the PIT-28 of the year you get it (art. 21 ust. 2a).
  Work Another Day [doesn't cover that PIT-28](#not-covered), and still takes the overpayment off your next transfer.

If the whole month is on zasiłek, no składki społeczne are due. [Fill in its DRA by hand](#dra-by-hand).

## Filing the DRA {#dra}

[File it before you pay](https://www.zus.pl/documents/10182/13876255/3913_25+Broszura_Obs%C5%82uga+rozlicze%C5%84_za+siebie_Kpk_WCAG.pdf/37d175c4-889b-d940-7793-0b3c205f70d7):
ZUS splits a payment according to the latest DRA it holds. A second DRA for a month is a correction, numbered 02.

### Importing the file {#dra-import}

Download the KEDU file from the month's page. In [eZUS](https://www.zus.pl/ezus/logowanie), open ePłatnik:

1. **Dokumenty**, **Dokumenty ubezpieczeniowe**, **Import KEDU**, and choose the file.
2. If a ZUS ZIPA is listed beside the DRA, leave it out: ZUS holds your details differently. Compare the PESEL, REGON,
   nazwa skrócona, names and date of birth on the seller's page with Dane płatnika in eZUS.
3. In **Dokumenty robocze**, **Weryfikuj**. If your business started in an earlier year, April's DRA has a blok XII, the
   rozliczenie składki zdrowotnej: compare it with the **Składka zdrowotna** card on the Overview of the year before.
   Then send the DRA, signed with Profil Zaufany.
4. The proof is in **Dokumenty wysłane**.
5. On the month's page, enter the date you sent it. Check that the składka zdrowotna matches the one in the file, and
   select **Record filing**. In April's file, compare it with blok XI: blok VI adds the rozliczenie składki zdrowotnej.

If you don't see ePłatnik in eZUS, [turn it on](https://www.zus.pl/portal/pomoc/epl0017.html) under **Ustawienia**,
**Konfiguracja profilu**, **Aktywacja ePłatnika**.

Keep a copy of each DRA for five years from the day you filed it (art. 47 ust. 3c of the ustawa o systemie ubezpieczeń
społecznych).

![A month's DRA step with Download KEDU file](screenshot:taxes-month-dra)

### Filling it in by hand {#dra-by-hand}

These DRAs cannot be imported:

- April's, if Work Another Day has no przychód for the year before, whose rozliczenie składki zdrowotnej it includes;
- a month of wakacje składkowe;
- a month in which [a pension](#insured-elsewhere) starts or ends part way through, because the kod tytułu changes;
- a month entirely on [zasiłek chorobowy](#zasilek-chorobowy);
- a correction.

Fill them in with [ePłatnik's wizard](https://www.zus.pl/documents/10182/167567/poradnik+ZUS+DRA.pdf): **Kreatory**,
**Obsługa rozliczenia**, **Nowy komplet rozliczeniowy**, then **Weryfikuj** and **Wyślij i zakończ**. The figures are on
the month's page, except April's rozliczenie składki zdrowotnej, which you work out from the year before's przychód
yourself.
Amounts take a comma and no spaces: 1234,50. Then record the filing on the month's page, with the składka zdrowotna
you entered.

### If the składka zdrowotna changes after filing {#dra-correction}

Recording an invoice payment after you filed the DRA, or issuing a correction invoice, can change a month's składka
zdrowotna. The month's page then shows the new figure. The rozliczenie składki zdrowotnej keeps using the figure your
DRA declared until you change it. If the new figure is right, file a corrected DRA in ePłatnik's wizard, then enter its
składka zdrowotna on the month's page and select **Save**.

ZUS takes the correction until 30 June of the next year (art. 81 ust. 2y of the health act). For 2026, file it before you
send the refund claim (RZS-R).

### When Weryfikuj objects {#dra-errors}

| Message                                                              | Fix                                                                                    |
| -------------------------------------------------------------------- | -------------------------------------------------------------------------------------- |
| Payer-only mode refused                                              | ZUS has nobody insured under your PESEL for the month. Register on ZUS ZZA or ZUS ZUA. |
| co najmniej jednej formy opodatkowania                               | Tick Ryczałt, and leave the other przychód and dochód fields empty.                    |
| wszystkie i tylko wymagane podstawy                                  | A podstawa for an insurance you do not have, such as chorobowe. Set it to 0,00.        |
| Brak zgłoszenia z podanym kodem tytułu                               | ZUS has you under another kod tytułu; Ubezpieczenia in eZUS shows which.               |
| Stopa procentowa składki wypadkowej jest niezgodna                   | ZUS set you a rate other than 1.67%, which Work Another Day can't use. [Fill the DRA in by hand](#dra-by-hand) with yours. |
| Dokument o podanym lub wyższym identyfikatorze został już przekazany | The month's DRA has gone. Number the correction 02.                                    |
| Nie prowadziłeś cały poprzedni rok                                   | Untick paying on the previous year's przychód.                                         |

## Paying {#paying}

Two transfers a month, and a third if you are an active VAT payer with [VAT](#vat) to pay. The month's page has what to
type into your bank. For the VAT, it is on the month's page of the VAT tab.

|             | To                                                                                                                | Title                                                                         |
| ----------- | ----------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- |
| **Ryczałt** | Your [mikrorachunek podatkowy](https://www.podatki.gov.pl/mikrorachunek-podatkowy), as a przelew podatkowy        | Symbol PPE, and the month the tax is for: `/TI/N1234567890/OKR/26M10/SFP/PPE` |
| **Składki** | Your own ZUS account, in eZUS under Składki i salda, or [looked up](https://www.zus.pl/eskladka/wyszukiwarka-nrs) | Any, with no period or symbol. One transfer for all of them.                  |
| **VAT**     | Your mikrorachunek podatkowy, as a przelew podatkowy                                                              | Symbol JPK-V7M, and the month: `/TI/N1234567890/OKR/26M10/SFP/JPK-V7M`        |

A payment is made on the day your account is debited (art. 60 &sect; 1 of the Ordynacja podatkowa).

![The ryczałt's transfer details for a month](screenshot:taxes-month-transfers)

## VAT-UE {#vat-ue}

If you supply services to businesses in other EU countries, file a VAT-UE for each month with such services, even if
you are exempt from VAT (art. 100 ust. 1 pkt 4 of the [VAT act](https://eli.gov.pl/eli/DU/2026/1263)). A month without
them needs none.

1. Before your first such service, register as a VAT-UE taxpayer on
   [VAT-R](https://www.biznes.gov.pl/pl/portal/ou305), part C.3. Enter the date on the seller's page under **Registered
   for VAT-UE from**.
2. Once the month is over and its invoices are issued, open the month on the year's VAT-UE tab and select **Produce
   VAT-UE**.
3. Enter the przychód from your PIT return for the year the form names (two years back), or 0 if you filed none.
   Select **Send**.
4. The UPO can take a few minutes. If the page is still waiting, reload it later.
   - Error 414 means the przychód, or your name, date of birth or NIP on the seller's page, does not match the tax
     office's records. Check that the przychód is from the year the form names. If the error comes back, call your tax
     office.
   - Error 461 means the Ministry refused a buyer's VAT number. Check the numbers in the month's rows. If they are
     right, file the VAT-UE in e-Urząd Skarbowy.
   - Error 411 means a VAT-UE for the month is already filed. Find it in e-Urząd Skarbowy. If it is this return,
     record it under **Filed elsewhere**. If it is another, delete this return and record that one under **Filed
     elsewhere**.
   - If the connection is lost while sending, send the return again. It may have reached the Ministry, and sending it
     again gets its UPO. Delete it only if e-Urząd Skarbowy doesn't show it.
   - If the page is still waiting a day after you sent it, check e-Urząd Skarbowy for the reference the page shows.
     Under **Record what e-Urząd Skarbowy shows**, record the filing if it is there, or select **Mark as not sent** to
     send it again.

<div class="off-demo" markdown>

Instead of sending it from here, you can upload the file from **Returns** with the
[Ministry's tool](https://klient-eformularz.mf.gov.pl/declaration-client/upload), or file in e-Urząd Skarbowy. Then
record the date and the UPO under **Filed elsewhere**.

</div>

<div class="on-demo" markdown>

On the demo, any przychód works.

</div>

It is due by the 25th of the next month.

A VAT-UE has one row for each buyer's VAT number: the net value of the month's invoices and corrections, in whole
złote. Each invoice goes into the month of the last day of the period it bills, at NBP's rate for the working day
before (art. 100 ust. 11 and art. 31a). That is the same month and rate as its przychód. A correction of a mistake goes
into the month of the invoice it corrects. A price lowered because of a later event goes into the month the correction
is issued.

A VAT-UE can list a buyer only if its VAT number is valid in [VIES](/guide/invoices/#vat). **Produce VAT-UE** checks
each number again:

- **Not valid**: file that month's VAT-UE in e-Urząd Skarbowy. If the number becomes valid later, save the buyer to
  check it again.
- **No answer**: the VAT-UE is still produced, unless VIES's last answer was **Not valid**. Check the number in VIES
  yourself before you file.

If the month's page tells you to file in e-Urząd Skarbowy, record the filing under **Filed elsewhere** afterwards. Work
Another Day then stops tracking the month.

If a month changes after you filed it, for example when a correction is issued, its page asks for a VAT-UEK. Send it
straight away (art. 101), the same way as a VAT-UE. **Produce VAT-UEK** lists only the rows that changed. If a buyer's
VAT number turns out to be wrong after the invoice was issued, file the VAT-UEK in e-Urząd Skarbowy and record it under
**Corrected elsewhere**. Work Another Day then stops tracking the month.

Keep each VAT-UE and its UPO for five years from the end of the year it was due (art. 112 of the VAT act).

## VAT {#vat}

For an active VAT payer (czynny podatnik VAT) who files every month.

On the seller's page, set **VAT** to **Active VAT payer** and enter the day your registration took effect. Each year's
taxes then have a **VAT** tab and a **Purchases** tab.

What you buy for the business counts in one of two ways:

- **From a supplier in Poland**: the supplier charges you VAT (podatek naliczony). You [deduct it](#vat-purchases) from
  the VAT you owe.
- **From a supplier abroad**, such as hosting or software: you [owe the VAT yourself](#vat-abroad), and usually deduct
  the same amount.

### Purchases in Poland {#vat-purchases}

1. Once the month is over, open the year's Purchases tab and select **Import from KSeF**. It adds the invoices your
   suppliers sent to KSeF that year. Your [KSeF token](/guide/ksef/#token) needs **Przeglądanie faktur**.
2. Under **Deduct VAT?**, choose an [answer](#vat-deduct) for each invoice and select **Save**. The answer you last gave
   for the same supplier is already chosen. You can't produce a month's JPK_V7M until each of its invoices has one.
3. If an invoice with VAT is not in KSeF, select **Add purchase** and enter it. A receipt (paragon) with your NIP for up
   to 450 zł counts as an invoice only if it was issued by 31 December 2026 (art. 145n). For a later purchase, ask for an
   invoice.
4. [Produce the month's JPK_V7M](#vat-month).

If KSeF has an invoice you added yourself, the import doesn't add it again but shows the two on the Purchases tab. Open
yours, check the amounts and save to keep its KSeF number. If the numbers differ, correct yours, or if they are two
invoices, add the other one with its KSeF number.

The import leaves out invoices without VAT, as they have nothing to deduct. **Not imported** names each invoice that is
not covered, such as one with reverse charge (odwrotne obciążenie), cash accounting (metoda kasowa) or a margin scheme
(procedura marży), and says what to do about it. An invoice stays on the list until you add it with its KSeF number,
import again or log out.

You deduct the VAT in the month you received the invoice, or in the month the supplier's VAT fell due if that is later
(art. 86 ust. 10 and 10b of the [VAT act](https://eli.gov.pl/eli/DU/2026/1263)). You receive an invoice in KSeF on the
day it gets its KSeF number (art. 106na ust. 3). If that month's JPK_V7M is already filed, the VAT goes in the first of
the next three months not filed yet (art. 86 ust. 11). To choose the month yourself, open the purchase and use
**Deduct in**. If a change reaches a month already filed, a notice names the month to [correct](#vat-corrections).

From 1 January 2027, a transfer for an invoice in KSeF must state its KSeF number, if you and the supplier are both
active VAT payers (art. 108g). The number is on the purchase's page.

KSeF keeps an invoice for 10 years from the end of the year it was issued in (art. 112aa). To see it, log in to
[Aplikacja Podatnika KSeF](https://ap.ksef.mf.gov.pl/), open **Lista faktur**, then **Faktury zakupowe**, and look it up
by its KSeF number.

#### Phone, energy, rent and leasing {#vat-by-invoice}

You can deduct the VAT on phone, internet, energy, rent and leasing in the month you received the invoice or in one of
the next three, even if you haven't paid or the period it covers ends later (art. 19a ust. 5 pkt 4 and art. 86 ust. 11).
The same goes for water, sewage, waste collection, security, and ongoing legal or office services (stała obsługa prawna
i biurowa).

- If you add the invoice yourself, enter the invoice date in **Service period ends**.
- If it comes from KSeF and its period ends in a later month than you received it, tick **Phone, energy, rent, leasing
  or similar** under **Deduct VAT?**. Otherwise its VAT is deducted in the month its period ends, which can be too late.
- If you have already answered it, open the purchase and enter the invoice date in **Service period ends**. To go back,
  select the date shown under it.

For anything else you pay in advance, such as a yearly subscription, enter the day you paid in **Paid on**. Until you
do, the VAT is deducted in the month the period ends. An invoice from KSeF that says when it was paid fills it in.

#### Corrections from suppliers {#vat-supplier-corrections}

A supplier's correction is a purchase of its own.

- A correction imported from KSeF gets the same answer as the invoice it corrects. If it corrects several invoices, or
  one that is not in your purchases, choose the answer yourself.
- If a correction raises the VAT on [phone, energy, rent, leasing or similar](#vat-by-invoice), it waits under **Deduct
  VAT?** with the invoice's answer chosen. Check it and select **Save**.
- If you later change **Service period ends** on an invoice, check it on a correction that raises its VAT too.
- If you add one yourself, enter the differences, with a minus where it lowers the invoice. If the form asks about the
  amounts, compare them with the correction, then tick **The amounts are as on the invoice**.

A correction that lowers the VAT counts in the month you received it, or in the month you deduct the invoice if that is
later (art. 86 ust. 19a).

#### Invoices unpaid for 90 days {#vat-unpaid}

If you haven't paid a supplier in Poland within 90 days after the due date, you must take back the VAT you deducted. You
do it in the month the 90th day falls in, unless you pay by the end of that month (art. 89b ust. 1 and 1a). If you paid
part, you take back the VAT on the rest.

Work Another Day doesn't track this. File that month's JPK_V7M elsewhere. Once you pay, you can deduct the VAT again in
the month you paid (ust. 4). File that month elsewhere too.

### Purchases from abroad {#vat-abroad}

When you buy a service from a supplier abroad, such as hosting or software, you owe the VAT on it, not the supplier.
This is import usług (art. 17 ust. 1 pkt 4). The VAT is 23% of the price. If you use the service for the business alone,
you deduct the same amount in the same month, so the VAT costs you nothing.

If you are not registered as a VAT-UE taxpayer, register on [VAT-R](https://www.biznes.gov.pl/pl/portal/ou305), part
C.3, before your first purchase of a service such as software from a supplier abroad. Give the supplier your VAT number,
starting with PL, and ask for invoices without VAT.

Select **Add purchase** on the Purchases tab for each service from a supplier abroad. Choose the invoice's PDF first, if
you have it: some PDFs fill in the form. Check the details and enter what is missing. Don't add a service you bought
only for private use.

If you bought something from abroad that is [not covered](#not-covered), such as an e-book, whose VAT is not 23%, don't
add it. File that month elsewhere, and record it under **Filed elsewhere** on the month's page.

The VAT is due for the month the purchase is taxed in, whatever the date on the invoice (art. 19a):

| Purchase                                                             | Taxed on                                       |
| -------------------------------------------------------------------- | ---------------------------------------------- |
| A subscription paid before its period ends                           | The day you were charged                       |
| A subscription or usage, such as API use, paid after its period ends | The last day of the period the invoice covers  |
| A one-off, such as a licence                                         | The day you got it, or were charged if earlier |

If the invoice came before its period ends, enter the day you were charged in **Paid on**. If you haven't paid yet, leave
it empty and enter it later. Until then, the purchase shows **Payment date missing**.

If a supplier abroad charged you Polish VAT on a service, leave that VAT out of the total. You can't deduct it. Ask the
supplier for a corrected invoice. If you bought goods in Poland and the invoice states the seller's NIP, choose Poland as
its country.

The price is converted to PLN at NBP's rate for the last working day before that day (art. 31a ust. 1). Purchases don't
go on the [VAT-UE](#vat-ue).

### Deduct VAT {#vat-deduct}

- **Yes**: you use the purchase for the business alone.
- **Half for a car**: you also use the car, van or motorcycle privately. It covers buying, leasing, fuel and repairs
  (art. 86a ust. 1 and 2).
- **No**: it is a hotel or a restaurant (art. 88 ust. 1 pkt 4), or you also use the purchase privately. The law lets you
  deduct the business part, but Work Another Day [can't](#not-covered). If the supplier is abroad, you pay its whole VAT.

To choose **Yes** for a car, van or motorcycle of up to 3.5 tonnes, you must use it for the business alone, keep a
mileage log (ewidencja przebiegu pojazdu) and report it on [VAT-26](https://eli.gov.pl/eli/DU/2021/1790). VAT-26 is due
by the 25th of the month after your first expense on it, and no later than the day you send that month's JPK_V7M
(art. 86a ust. 4 and 12). If you file it late, **Yes** applies only from the 1st of the month you file it in (ust. 13). A
goods vehicle certified by a vehicle inspection station needs neither the log nor VAT-26 (ust. 9 and 10).

If a purchase in Poland goes in your wykaz środków trwałych, tick **Fixed asset in your wykaz środków
trwałych**. The JPK_V7M lists the VAT on these separately.

### Each month {#vat-month}

File a JPK_V7M for every month from the one your registration took effect in, even with nothing to report. It lists your
invoices and your purchases. It is due by the 25th of the next month. A correction that changes no amount is left out of
it.

If a client is a private person, issue its invoice elsewhere and add it to the register. File that month's JPK_V7M
[elsewhere](#not-covered) too.

If your services are marked [GTU_12](#vat-gtu-12), select **Services marked GTU_12** on the contract first. If the
client is a [related party](#vat-tp), select **Client is a related party**.

1. Issue the month's invoices. [Import](#vat-purchases) or add its purchases, with the payment date of any you paid in
   advance.
2. Once the month is over, open it on the VAT tab and select **Produce JPK_V7M**. File the months in order.
   - In your first month in Work Another Day, the page may ask for the **Excess VAT carried over** from the month
     before. Enter field P_62 of that month's JPK_V7M, or 0 if it has none.
   - If you deduct more VAT than you owe, choose whether to carry it over or [ask for a refund](#vat-refund).
3. Enter the przychód from your PIT return for the year the form names (two years back), or 0 if you filed none. Select
   **Send**.
4. The answer comes within a few hours. Error 419 means the przychód does not match the tax office's figure.
   - If the connection is lost while sending, reload the page an hour later. If the file did not reach the Ministry, the
     page says so and you can send it again.
   - If the page is still waiting a day after you sent it, check e-Urząd Skarbowy for the reference the page shows.
     Under **Record what e-Urząd Skarbowy shows**, record the filing if it is there, or select **Mark as not sent** to
     send it again.

<div class="off-demo" markdown>

Or download the file, send it with [Klient JPK_WEB](https://e-mikrofirma.mf.gov.pl/jpk-client), and record the date and
the UPO under **Filed elsewhere**.

</div>

<div class="on-demo" markdown>

On the demo, any przychód works.

</div>

If the month's page tells you to file elsewhere, do that, and record the date and the figures under **Filed elsewhere**.

### Refund {#vat-refund}

If a month deducts more VAT than you owe, its page asks what to do with the **Excess VAT** when you produce its first
JPK_V7M:

- **Carry over**: it lowers the VAT of the next month.
- **Refund to your bank account**: enter how much. The rest is carried over.

| The month has                            | The refund is due within                 |
| ---------------------------------------- | ---------------------------------------- |
| A sale taxed in Poland, or a sale abroad | 40 days of filing (art. 87 ust. 2 and 5) |
| No such sale                             | 180 days of filing (ust. 5a)             |

The tax office can take longer if it checks the refund. It pays into the account it has for your business, which must be
with a bank or SKOK in Poland. You [report your accounts](/guide/starting-a-jdg/#bank) in CEIDG.

If you delete a JPK_V7M that asks for a refund, choose the refund again. Once a JPK_V7M is filed, you can't change the
choice in Work Another Day. A correction keeps the refund. If it leaves less excess VAT than the refund, file the
correction elsewhere.

### GTU_12 {#vat-gtu-12}

A JPK_V7M marks sales of these services with GTU_12 (par. 10 ust. 3 pkt 2 lit. b of the
[regulation](https://api.sejm.gov.pl/eli/acts/DU/2021/1179/text.pdf)). Programming is not one of them.

| Services                                     | PKWiU                                                                                                                                                                          |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Consulting, including legal and tax          | 62.02.1, 62.02.2, 66.19.91, 69.20.3, 70.22.11, 70.22.12, 70.22.13, 70.22.14, 70.22.15, 70.22.16, 70.22.3, 71.11.24, 71.11.42, 71.12.11, 71.12.31, 74.90.13, 74.90.15, 74.90.19 |
| Accounting and financial audit               | 69.20.1, 69.20.2                                                                                                                                                               |
| Legal                                        | 69.1                                                                                                                                                                           |
| Management                                   | 62.03, 63.11.12, 66.11.19, 66.30, 68.32, 69.20.4, 70.22.17, 70.22.2, 90.02.19.1                                                                                                |
| Head offices                                 | 70.1                                                                                                                                                                           |
| Marketing and advertising                    | 73.1                                                                                                                                                                           |
| Market research and public opinion polls     | 73.2                                                                                                                                                                           |
| Research and development                     | 72                                                                                                                                                                             |
| Training and other education outside schools | 85.5                                                                                                                                                                           |

The option covers every invoice of the contract. If you forgot it, select it: each month already filed then asks for a
correction. If your services change, end the contract and add a new one for the new services.

### Related parties {#vat-tp}

A JPK_V7M marks sales to a related party (podmiot powiązany) with TP, whatever the price (par. 10 ust. 4 pkt 3 of the
[regulation](https://eli.gov.pl/eli/DU/2019/1988)). A client is one, for example, if you or a close relative
(art. 23m ust. 1 pkt 4 and ust. 2 of the [PIT act](https://eli.gov.pl/eli/DU/2026/592)):

- hold at least 25% of its shares, votes or profits, directly or through another company;
- can decide what it does, for example as its only board member;
- run it as your own business.

A close relative is your spouse, or a relative or in-law up to the second degree, such as a parent, child or sibling.

Select **Client is a related party** on the contract. It covers every invoice of the contract, corrections included. If
you forgot it, select it: each month already filed then asks for a correction.

What counts is whether you were related when the service was done. If that changes during a contract, end the contract and
add a new one.

### Paying the VAT {#vat-paying}

Pay by the 25th of the next month too. The month's page has the [transfer details](#paying). Record the payment there.

If you pay late, you may owe interest from the day after the due date. Work it out with the
[interest calculator](https://podatki.gov.pl/narzedzia/kalkulator-odsetek-za-zwloke-od-zaleglosci-podatkowych-oraz-oplaty-prolongacyjnej).

### Corrections {#vat-corrections}

If you find a missing purchase or a mistake after filing, add or correct it. Its month then asks for a correction.
Select **Produce correction** and send it within 14 days of finding the mistake (art. 109 ust. 3e).

If you entered the month's figures yourself under **Filed elsewhere**, correct it elsewhere too. Then record the new
figures under **Corrected elsewhere**.

If the VAT to pay went up, pay the difference. You may owe interest on it from the day after the month's due date. A
forgotten purchase from abroad with its VAT deducted usually adds nothing to pay. A forgotten invoice from a supplier in
Poland usually needs no correction: its VAT is deducted in the first of the next three months you haven't filed.

A correction can change the VAT carried over to the next month. The next month then asks for a correction too.

Keep each JPK_V7M and its UPO, and each supplier's invoice that is not in KSeF, for five years from the end of the year
the VAT was due (art. 112).

## After the year {#after-the-year}

### PIT-28 {#pit-28}

File it between 15 February and 30 April. A return sent before 15 February counts as filed on 15 February.

1. Enter your home address on the seller's page, and choose the tax office for it. Once you choose the województwo,
   the list shows only its offices.
2. Once the year is over and December's ryczałt is paid, open the year's PIT-28 tab. To give 1.5% of your tax to an
   OPP, enter its KRS number under **1.5% for an OPP**. The tax office passes it on only if you file on time, or correct
   a return filed on time within a month of the deadline, and pay the year's ryczałt in full within two months of the
   deadline. Accept the pouczenia and select **Produce the file**. To change a filed return, select **Produce a
   correction**.
3. Enter the przychód from your PIT return for the year two years before the year you send it, or 0 if you filed none.
   Enter your own przychód to the grosz, not a total with your spouse's. On a PIT-28 for 2025, it is position 63. The
   [Ministry's FAQ](https://podatki.gov.pl/e-deklaracje-zloz-deklaracje-podatkowa-online/pytania-i-odpowiedzi), question
   3, names the position on the other returns, PIT-40A from ZUS included. Select **Send**. Your name, date of birth and
   NIP are taken from the seller.
4. The UPO can take a few minutes. If the tab is still waiting, reload it later.
   - Error 414 means the przychód or one of your details does not match the tax office's. If it comes again, call your
     tax office.
   - Error 411 means a return for the year is already filed. Check in e-Urząd Skarbowy which one. If it is this return,
     sent before by a send that lost its connection, record it under **Filed elsewhere**. If it is another,
     delete this return, record that one under **Filed elsewhere**, then select **Produce a correction**.
   - Error 410 on a correction means it can't be sent from here. File it in e-Urząd Skarbowy and record it under
     **Filed elsewhere**.
   - If the connection is lost while sending, send the return again. It may have reached the Ministry, and sending it
     again gets its UPO. Delete it only if e-Urząd Skarbowy doesn't show it.
   - If the tab is still waiting a day after you sent it, check e-Urząd Skarbowy for the reference the tab shows. Under
     **Record what e-Urząd Skarbowy shows**, record the filing if it is there, or select **Mark as not sent** to send
     it again.

If you record a payment or an invoice for the year after producing the return, delete the return and produce it again.

If a send is refused or still waiting close to 30 April, check e-Urząd Skarbowy.

<div class="off-demo" markdown>

Or file it in [e-Urząd Skarbowy](https://www.podatki.gov.pl/e-urzad-skarbowy), in
[Twój e-PIT](https://www.podatki.gov.pl/twoj-e-pit), where you enter the przychód from your business yourself: take it,
and the składki, from the year's page. Then delete any return you produced here and did not send, and record the filing
under **Filed elsewhere**.

</div>

<div class="on-demo" markdown>

On the demo, any przychód works.

</div>

![The PIT-28 tab's send form, with the authorising przychód](screenshot:taxes-pit28-send)

The year's ryczałt is worked out over the whole year: its przychód, less the składki społeczne and half the składka
zdrowotna paid during it. The return then takes off the ryczałt you paid for the months. If you paid more, the return
claims the difference back.

If the filed return leaves anything to pay, pay it to your mikrorachunek podatkowy by 30 April. Then record it under
**PIT-28** on the year's Overview: enter the day you paid and select **Record payment**. For a return filed elsewhere
or corrected since, enter the amount you paid too. It stays due until you do. If a correction raises the amount, record
the rest the same way.

This payment covers any month's ryczałt still unpaid when you filed, so those months no longer ask for it. December's is
still due by 20 January, unless you have paid the PIT-28 in full. You may owe
[interest](https://podatki.gov.pl/narzedzia/kalkulator-odsetek-za-zwloke-od-zaleglosci-podatkowych-oraz-oplaty-prolongacyjnej)
on a month's ryczałt from the day after its due date. If you paid one before filing but did not record it, open the
month and use **Paid before the PIT-28 was filed**.

If the year changes after you file, for example because you add an invoice, or a payment you made before filing, the
PIT-28 tab and the Overview ask for a correction and say how much more or less it leaves to pay or gives back. Select
**Produce a correction** and send it. If it can't be produced here, file it in e-Urząd Skarbowy and record it under
**Filed elsewhere**. Until you file it, pay what the filed return states. If the correction leaves more to pay, you may
owe interest on the difference. After a return filed elsewhere, changes are not noticed.

If you filed a JPK_EWP for the year too, check whether it needs a correction. Nothing asks you for one.

### Pouczenia {#pouczenia}

A PIT-28 states these in Polish, worded by the year's form, under Pouczenia on its last page. In English:

#### 2026 {#pouczenia-2026}

On page 10 of the [PIT-28(28) form](https://www.gov.pl/attachment/89f251c2-a028-473a-bf5c-d07cc4300806#page=10).

1. If the amount due in position 237 is not paid on time, or is paid only in part, this return is the basis for issuing
   an enforcement order, including for interest on the amounts in positions 239-250, under art. 3a § 1 pkt 1 of the Act
   of 17 June 1966 on enforcement proceedings in administration.
2. Giving false information or concealing the truth, and so exposing the tax to a shortfall, carries liability under the
   Fiscal Penal Code.

#### 2025 {#pouczenia-2025}

On page 10 of the [PIT-28(27) form](https://www.gov.pl/attachment/c556126b-8438-424c-a374-128bc219d479#page=10).

1. If the amounts due in positions 237 and 239-250 are not paid on time, or are paid only in part, this return is the
   basis for issuing an enforcement order, under art. 3a § 1 pkt 1 of the Act of 17 June 1966 on enforcement
   proceedings in administration.
2. Giving false information or concealing the truth, and so exposing the tax to a shortfall, carries liability under the
   Fiscal Penal Code.

### JPK_EWP {#jpk-ewp}

The ewidencja przychodów as a file, filed separately from the PIT-28 by the same deadline. Work Another Day reminds you
of it from tax year 2027. You
[must file it for 2026 too](https://www.gov.pl/web/kas/struktury-jpk-w-podatkach-dochodowych), and are reminded of it, if
you were an active VAT payer who files every month (JPK_V7M) on 1 January 2026, or on the day you started your business
if that was later in 2026. If you file every quarter (JPK_V7K), you
[start with 2027](https://eureka.mf.gov.pl/informacje/podglad/668277): ignore the reminder for 2026.

For a year with nothing in the register there is no file to produce and no reminder, as a JPK_EWP needs at least one
entry. The rules don't settle whether such a year needs one: ask your tax office.

1. Once the year is over, select **Produce the file** on the year's JPK_EWP tab. **Produce a correction** makes a
   second file that corrects the first.
2. Enter the przychód from your PIT return for the year two years before the year you send it, or 0 if you filed none.
   Select **Send**. Your name, date of birth and NIP are taken from the seller.
3. The answer comes within a few hours. Error 419 means the przychód does not match the tax office's figure.
   - If the connection is lost while sending, reload the tab an hour later. If the file did not reach the Ministry, the
     tab says so and you can send it again.
   - If the tab is still waiting a day after you sent it, ask your tax office whether it has the file. Under **Record
     what the tax office says**, record the filing if it does, or select **Mark as not sent** to send it again.

If the year's register changes after producing the file, delete the file and produce it again.

<div class="off-demo" markdown>

Or download the file, send it with [Klient JPK_WEB](https://e-mikrofirma.mf.gov.pl/jpk-client), and record its UPO.

</div>

<div class="on-demo" markdown>

On the demo, any przychód works.

</div>

![The JPK_EWP tab's send form, with the authorising przychód](screenshot:taxes-jpk-send)

### Rozliczenie składki zdrowotnej {#settlement}

In the April DRA's [KEDU file](#dra-import): see [Składka zdrowotna](#health). The file needs the year complete: every
invoice with its PLN figure, your earlier revenue if you joined during the year, and the składka zdrowotna of each of
its DRAs. April's page says what is missing. If Work Another Day has no przychód for the year,
[fill the DRA in by hand](#dra-by-hand).

If the amount rises after you recorded it as paid, the year's Overview shows what is left to pay. Record the rest the
same way.

## The register {#register}

The ewidencja przychodów (art. 15 of the ryczałt act, [rozporządzenie](https://eli.gov.pl/eli/DU/2025/1294)), kept from
your invoices and the [entries you add](#earlier) from before your first month in Work Another Day:

| Entry                          | Dated                                                                          | In PLN at                                                               |
| ------------------------------ | ------------------------------------------------------------------------------ | ----------------------------------------------------------------------- |
| An issued invoice              | The last day of the period it bills                                            | NBP's rate the working day before                                       |
| An FX difference, gain or loss | The day the money arrived, or the last day of the period billed if it is later | NBP's rate the working day before the money arrived, less the invoice's |
| A correction of a mistake      | As the invoice it corrects                                                     | The corrected invoice's rate                                            |
| A correction for a later event | The day it is issued                                                           | The corrected invoice's rate                                            |

If you issue an invoice elsewhere, such as to a private person, select **Add entry** on the Register tab and fill in
each column from the invoice.

For a buyer in Poland, enter the country, and the NIP if it is a business:

- Without the country, the invoice is not counted towards the [limit of the VAT exemption](/guide/starting-a-jdg/#vat-limit).
- With your client's NIP, the client's month counts as invoiced. If the entry is for something else, such as a
  correction, select **New invoice** on the contract's Invoices tab, then **Create invoice** beside the month, and
  confirm.

Invoices with VAT at the 5.5% rate can't be issued here. Issue each elsewhere, then add it with the issue date in
**Entered on**. File the JPK_V7M [elsewhere](#not-covered) for both the month of its przychód and the month you issued it
in. A JPK_EWP you upload states the day each invoice was entered, so check that date on its entries. The reason is
construction (roboty budowlane):

- Its VAT for a business is due when you issue the invoice (art. 19a ust. 5 pkt 3 lit. a).
- Its invoice over 15,000 zł gross must be marked for split payment (art. 106e ust. 1 pkt 18a).

Manufacturing, and road haulage in vehicles that carry over 2 tonnes, are at the same rate, and Work Another Day can't
tell them apart from construction.

Keep the records five years from the end of the year the tax was due (art. 86 &sect; 1 and art. 70 &sect; 1 of the
Ordynacja podatkowa). KSeF keeps the invoices sent to it, but not the register. For services supplied abroad, also keep
the contract, the invoices, the bank statements and the PDF from **Download records** on the contract's Invoices tab.

![The Register tab: an invoice and an FX difference](screenshot:taxes-register)

## Joining mid-year {#joining}

If your business ran before you started using Work Another Day, bring over what you kept elsewhere in **Joining
mid-year**. Open it from the dashboard, from the Overview of your first month's year, or from the notice after setup.
Do the steps in any order, over days. Each step is saved when you press **Continue**:

1. **First month**: your first month in Work Another Day. Months before it are not listed as due, and a contract doesn't
   offer to invoice them. Choose the month after the last one you invoiced in your previous tool, once that month has
   started.
2. **Earlier revenue**: the year's [entries from before your first month](#earlier), then a check that they are
   complete.
3. **Paid for** the year before: its December składki and rozliczenie składki zdrowotnej, if you paid them after it
   ended ([The year before](#paid-in)).
4. **Paid to ZUS**: the składki you paid for each earlier month ([Earlier payments and DRAs](#earlier-payments)).
5. **Check DRAs**, optional: your DRAs from ePłatnik compared with the figures here
   ([Importing the DRAs](#earlier-dras)).
6. **Ryczałt paid**: the ryczałt you paid for the earlier months, as one total.
7. **Check e-Urząd Skarbowy**, optional: your tax account compared with the figures here
   ([Earlier payments and DRAs](#earlier-payments)).

Steps that don't apply to you are left out. **Done** shows what you brought over and what is due next. The dashboard
shows Joining mid-year until the steps that aren't optional are done, and again if a change undoes one, such as
deleting an earlier entry.

Each step keeps the same records as the Register tab, each month's page and the Overview. You can enter or change them
there instead, before or after Joining mid-year.

Under a contract with a limit on days, [book off](/guide/contracts/#limit) the days you have already taken this year.

You don't need your last invoice number. Work Another Day numbers each month's invoices
[YYYYMM-n](/guide/invoices/#numbers), and skips any number already in the register.

### Earlier revenue {#earlier}

If your business ran earlier in the year of your first month in Work Another Day, add the entries from your previous
register. Your przychód, ryczałt, składka zdrowotna, PIT-28 and JPK_EWP then cover the whole year. In **Earlier
revenue**, choose where you kept your register, and it offers the way in that fits. The Register tab of that year has
them all:

- To bring them all at once, produce a JPK_EWP covering those months in the tool you used before, then select **Upload
  JPK_EWP** on the Register tab of that year. Entries from your first month on are left out. Uploading again replaces
  the entries from your previous upload. It also replaces entries imported from KSeF for invoices in the file, and keeps
  their payment dates. Entries you typed in stay.
- To bring in invoices you issued in other software, select **Import from KSeF** and choose the ryczałt rate. Invoices
  in a foreign currency are converted to PLN at NBP's rate, as for invoices issued here. Invoices already in the
  register are left out. Importing again replaces the entries from your previous import. Your
  [KSeF token](/guide/ksef/#token) needs **Przeglądanie faktur**.
- To type one in, select **Add entry** and copy each column from your previous register. Enter the net amount in the
  invoice's currency. An amount in a foreign currency is converted to PLN at NBP's rate, as for invoices issued here.
- For an invoice in a foreign currency, imported or typed in, enter the day it was paid under **Paid on**, when you add
  it in Earlier revenue or on its entry. The register then adds its FX difference, as for invoices issued here.
  Importing or uploading again keeps the payment dates.
- For an FX difference on an invoice entered in PLN and paid later, or on last year's invoice paid this year, select
  **Add entry**, choose **FX difference** (on the Register tab, tick **FX difference on an earlier invoice**) and enter
  the invoice's number. It can be dated after your first month.
- For an invoice in a foreign currency that was corrected later, leave **Paid on** empty. Add its FX difference
  yourself, worked out on the invoice as corrected.

The KSeF import finds only invoices issued in KSeF: from April 2026, or from February 2026 if you already used it
then. Type in or upload the others:

- invoices issued before then;
- invoices you issued outside KSeF, such as to private persons or under the 10&nbsp;000&nbsp;zł monthly limit;
- invoices the import tells you to add yourself, such as korekty and advance invoices.

To change or delete an entry, select its number in the register. An imported entry you change stays when you import
again.

The register and Earlier revenue say revenue may be counted twice where an entry with no KSeF number repeats others of
its month:

- it is the month's total, named with no figure but the year, such as March 2026, and the month's invoices come to the
  same; or
- it is an invoice entered again with its number written another way, such as FV 3/2026 and FV/03/2026.

Delete the entry that repeats the revenue. If they are different invoices, leave both.

Once you [import your DRAs](#earlier-dras), the last page of Earlier revenue shows the przychód you declared to ZUS
beside your entries. Both are counted from 1 January. The DRA's figure is less the składki społeczne you paid, so it can
be lower. **Gap** marks a month where that doesn't explain the difference: look for an entry that is there twice, or one
that is missing. A DRA whose składka zdrowotna is based on last year's przychód shows no figure.

### Earlier payments and DRAs {#earlier-payments}

For the months before your first month, record what you paid and what each DRA declared. Then the składki deducted from
your przychód and the rozliczenie składki zdrowotnej cover the whole year.

**Paid to ZUS** in Joining mid-year records the składki for all the months at once. It works out each month's DRA and
asks whether you paid them all in full, in the month shown. If you didn't, select **No**, then **Change** on each month
that differs and enter what you paid.

Or open each month from the Overview:

1. Under **DRA**, enter the składka zdrowotna from the DRA you filed for the month, and select **Save**. Or
   [import the DRAs](#earlier-dras) for all the months at once.
2. Under **Składki**, enter the date and the amount you paid, and select **Record payment**.

Składki reduce przychód in the month you paid them, not the month they are for. Enter the total you paid: it is split
between the składki in proportion to the month's DRA.

If a month has no składka zdrowotna from a DRA yet, it is what you paid less the składki społeczne, if that is the
amount of one of the [three bands](#health). Otherwise, it is the one worked out here. Until every earlier month has its
składka zdrowotna, the rozliczenie składki zdrowotnej shows no amount.

Enter the ryczałt you paid for those months in **Ryczałt paid** in Joining mid-year, as one total. Your PIT-28 takes it
off the ryczałt for the year.

To check that total against the tax office's records, import your tax account in **Check e-Urząd Skarbowy** in Joining
mid-year:

1. In [e-Urząd Skarbowy](https://www.podatki.gov.pl/e-urzad-skarbowy), open **Rozliczenia**. A sole trader's taxes are
   under **Konto osobiste**.
2. Open **Szczegóły transakcji PPE** and export them to XLSX.
3. In Check e-Urząd Skarbowy, choose the file and select **Import**.

It compares each month's ryczałt and payment with the figures worked out here, and sets **Ryczałt paid** to the payments
the tax office received. A month whose ryczałt is in the file with no payment counts as not paid. For a month not in the
file at all, or with several payments, it counts the ryczałt worked out here. The export may not reach back to January.
If it doesn't, check those months against your bank statement.

#### The year before {#paid-in}

If you were in business the year before your first month's year, you may have paid two things for it after it ended.
Both reduce the przychód of the year you paid them in:

- December's składki;
- the rozliczenie składki zdrowotnej.

The **Paid for** step in Joining mid-year (for example **Paid for 2025**) records them: you enter the month you paid and
the amount. It takes December's amount as the whole DRA, so it doesn't ask for the składka zdrowotna. If you paid
December's składki in December itself, or not at all, tick the box under it instead.

Or record each on the Overview of the year it is for, in the **Paid in** card, with the date you paid: December's
składki with the składka zdrowotna from December's DRA, or with **Wakacje składkowe in December** ticked.

#### Importing the DRAs {#earlier-dras}

Instead of typing each składka zdrowotna, import the DRAs ZUS holds:

1. In [ePłatnik](https://www.zus.pl/ezus/logowanie), open
   [Dokumenty w ZUS](https://www.zus.pl/portal/pomoc/epl0018.html).
2. Tick the DRAs for the months before your first month, select
   [Eksport](https://www.zus.pl/portal/pomoc/eksport_dokumentow.html) and choose KEDU 5.5 or later. If there is no
   **Eksport**, select **Pobierz komplet rozliczeniowy** for each month, then export the DRAs from **Dokumenty
   wysłane**.
3. In **Check DRAs** in Joining mid-year, or with **Import DRAs** on the Overview of your first month's year, choose the
   file and select **Import**. Check DRAs also lists where your DRAs differ from the figures here, and why.

Each month takes the składka zdrowotna from its latest DRA, so a korekta replaces the original. The import also replaces
a składka zdrowotna you typed in. Składki you already recorded keep the amount you paid, split again by the DRA's
składka zdrowotna, December's included. DRAs for your first month and later are left out; record those on each month's
page.

### Known gaps {#joining-gaps}

- You can't correct an invoice issued in another tool here. Issue the korekta in that tool, then add it with **Add
  entry** on the Register tab. For a korekta of a mistake, enter the Data uzyskania przychodu of the invoice it
  corrects.
- An earlier month's payment made in more than one transfer can't be recorded.
- Days of [zasiłek chorobowy](#zasilek-chorobowy) can't be entered for December of the year before your first month's
  year. If you paid less for them, the payment is refused or its składki społeczne come out too high.
- What you overpaid for zasiłek chorobowy in a month before your first month doesn't come off your later payments. If ZUS
  counts it towards a payment for your first month or later, too much comes off your przychód.
- A contract doesn't offer to invoice a month before your first month. Issue that invoice in your previous tool. If its
  **Data uzyskania przychodu** is in your first month's year and before your first month, add it with **Add entry**.
- **Upload JPK_EWP** and **Import from KSeF** take only rows dated before your first month, and **Earlier revenue**
  only invoices dated before it. Add a later invoice, or a later FX difference on an earlier one, with **Add entry** on
  the Register tab.
- If **Import DRAs** refuses a file ePłatnik exported, enter each month's składka zdrowotna by hand.
- If **Import from KSeF** keeps saying KSeF is still preparing your invoices, upload a JPK_EWP or type the entries in.

{{ addons taxes-sections }}

## Not covered {#not-covered}

- Filing and paying for months before your first month in Work Another Day, and the PIT-28 and JPK_EWP of earlier
  years. Do these as you did before. For what else joining mid-year leaves out, see [Known gaps](#joining-gaps).
- FX differences on your own funds, when you sell currency you were paid in
  ([różnice kursowe od środków własnych](https://poradnikprzedsiebiorcy.pl/-roznice-kursowe-od-srodkow-wlasnych)). They
  are przychód all the same.
- FX differences on money you return to a client in another currency.
- A correction for a later event larger than the whole year's przychód. The rest does not come off the next year's.
- Ulga na start given up before its 6 months end. The remaining months show no składki społeczne, though you owe them.
- Mały ZUS Plus.
- Beside [a job or a pension](#insured-elsewhere):
  - not owing the składka zdrowotna when your pay or pension and your przychód are both low (art. 82 ust. 8 and 9b of the
    health act);
  - paying składki społeczne by choice;
  - a renta z tytułu niezdolności do pracy, which has another kod tytułu, so don't import the DRA file;
  - a second job or pension after a break, or a pension that starts while you have a job. Its dates replace the first's,
    whose months are then worked out with składki społeczne.
- Zasiłek opiekuńczy. Its days don't reduce the składki here. Ask ZUS whether they reduce yours.
- Zasiłek macierzyński, during which your business may owe no składki.
- Paying the składka zdrowotna on the previous year's przychód.
- JPK_ST, the wykaz środków trwałych, due with JPK_EWP from tax year 2029:
  [the years 2026-2028 are exempt](https://eli.gov.pl/eli/DU/2026/1697). You must still keep the wykaz itself.
- Liniowy and skala.
- A VAT-UE for a month with any of these. File it in e-Urząd Skarbowy instead:
  - an invoice in another currency than PLN issued or paid before the end of the period it bills;
  - an invoice paid in an earlier month than that period ends in;
  - an invoice issued elsewhere to a business in another EU country;
  - a correction raising the price because of a later event;
  - a service exempt in the buyer's country;
  - a service supplied where it takes place rather than where the buyer is: property, passenger transport, events,
    restaurants and short-term vehicle hire;
  - a buyer without a VAT number, or whose VAT number is not valid in VIES;
  - a buyer outside its country's VAT territory, such as the Canary Islands, or in Monaco, which is reported with a
    French VAT number.
- The VAT-9M of a seller exempt from VAT, for services bought from abroad.
- For an active VAT payer:
  - filing every quarter (JPK_V7K);
  - goods from abroad;
  - services from abroad with another VAT rate in Poland, such as e-books, or exempt there, such as insurance;
  - services abroad taxed where they take place, such as hotels, restaurants and tickets to events you attend in person;
  - deducting part of a purchase's VAT, other than half for a car. This includes the part you deduct if some of your
    sales are exempt (art. 90), and later adjustments for fixed assets (art. 90a and 91);
  - a purchase with only part of its price paid in advance;
  - a credit note from a supplier abroad, or a discount or refund after the purchase;
  - a VAT refund within 25 days (art. 87 ust. 6 and 6a) or 60 days (ust. 5a), or one put towards other taxes;
  - an invoice with VAT at the 5.5% ryczałt rate, for [construction, manufacturing or some road haulage](#register);
  - an invoice with VAT over 15,000 zł gross for another service in annex 15 to the VAT act, or for construction at
    another rate. It must say **mechanizm podzielonej płatności** (art. 106e ust. 1 pkt 18a). Issue it elsewhere;
- A JPK_V7M for a month with any of these. File it elsewhere instead:
  - a purchase from abroad that is not covered above;
  - an invoice from a supplier in Poland with reverse charge (odwrotne obciążenie);
  - VAT to deduct on an invoice with cash accounting (metoda kasowa) you paid that month;
  - VAT to take back on an [invoice unpaid for 90 days](#vat-unpaid), or to deduct again once you pay it;
  - an invoice in another currency than PLN issued or paid before the end of the period it bills;
  - an invoice paid in an earlier month than that period ends in. File that earlier month elsewhere too;
  - a correction raising the price because of a later event;
  - an invoice to a buyer without a tax number;
  - an invoice to a buyer in the EU whose VAT number is not valid in VIES, or to a buyer in Monaco;
  - an invoice issued elsewhere;
  - a service bought from a [related party](#vat-tp) abroad. The file must mark it TP;
  - an invoice with VAT for a period that ended before your VAT registration, or an exempt one for a period that ended
    after it;
  - a service to a client in Poland whose VAT is due when you issue the invoice (art. 19a ust. 5 pkt 4), such as rent,
    leasing, telecommunications, security, and ongoing legal or office services (stała obsługa prawna i biurowa). Work
    Another Day can't recognise these and puts their VAT in the month billed;
  - a VAT registration that took effect after the 1st of the month.
- From 1 January 2027, przychód from a related party (podmiot powiązany) for the services at
  [8.5% and 12.5%](#month-by-month). It is taxed at 15% instead of 12.5%, and at 17% from the first złoty for letting
  intellectual property other than copyright works
  ([Dz.U. 2026 poz. 1585](https://eli.gov.pl/eli/DU/2026/1585)).
- A PIT-28 with any of these. File it in e-Urząd Skarbowy instead:
  - a year's przychód below zero at one of its ryczałt [rates](#month-by-month), for example an FX loss on last year's
    invoice at a rate you no longer bill at;
  - reliefs (PIT/O) or any other attachment;
  - przychód from anything other than your business;
  - a home address abroad;
  - a correction claiming back more than 10 000 zł, which needs written reasons (art. 81 &sect; 2b of the
    [Ordynacja podatkowa](https://eli.gov.pl/eli/DU/2026/846)). Record it under **Filed elsewhere**;
  - the adjustments in part H for unpaid invoices and purchases, or for an unpaid invoice deducted in an earlier year
    and paid since;
  - quarterly ryczałt;
  - the cash method;
  - selling business assets;
  - składki ZUS refunded to you;
  - składki paid in the year for a month taxed another way;
  - a refund account;
  - a business suspended or closed during the year.
