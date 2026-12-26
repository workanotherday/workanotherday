# Known gaps

What the application does not do, where that is not obvious. The README lists the main ones, and the end of the
[guide's chapter on taxes](../wad/guide/taxes.md) the months and returns to file elsewhere.

- **A year with revenue below zero at one ryczałt rate has no PIT-28.** A correction or an FX loss can leave it so. It is
  not settled whether that lowers the revenue at another rate (art. 6 ust. 1c and art. 12 ust. 3 of the ryczałt act). The
  ryczałt worked out here leaves the loss out. File the return elsewhere.
- **The ryczałt rates for related parties are not worked out.** From 1 January 2027, revenue from a related party is
  taxed at 15% instead of 12.5% over 100,000 zł a year (art. 12 ust. 1 pkt 4), and at 17% from the first złoty for
  letting intellectual property other than copyright works (pkt 1 lit. b). Dz.U. 2026 poz. 1585 art. 3 and 4.
- **Suspension is not recorded.** A business suspended in CEIDG owes no social or health contributions for a full
  calendar month of suspension, but a month with one active day owes health in full. Revenue during a suspension does
  not count towards the health contribution. Here every month is counted as active, so the dues and the health
  settlement of a suspended business come out too high.
- **Zasiłek opiekuńczy does not reduce the składki społeczne.** Art. 18 ust. 10 of the social insurance act reduces the
  base for the insured person's own incapacity for work. No official text says whether care of a family member counts.
- **A month entirely on zasiłek chorobowy has no DRA file.** ZUS's guides show no such DRA, so it is filled in by hand,
  as a corrected DRA is.
- **An overpayment for zasiłek chorobowy comes off only the same kind of składki.** Społeczne lower later społeczne, and
  FP and FS later FP and FS. If they are no longer owed, for example after a job starts, the rest never comes off the
  składka zdrowotna, and the transfer shown is higher than ZUS needs.
- **An overpayment for zasiłek chorobowy only lowers the transfers of later months.** A refund by ZUS is not recorded.
  If the days are lowered, or the month's składka zdrowotna is raised, once the overpayment has come off a payment, what
  ZUS is then owed is not added to the next transfer. A payment made before the days were last changed, but recorded
  after it, is recorded in full. Nothing comes off for a month before the first month here, and December of the year
  before takes no days.
- **One job or pension beside the business is kept.** The dates of a second job after a break, or of a pension that
  starts beside a job, take the first's place, which changes the first's months: they are then worked out with składki
  społeczne. What was recorded as paid stays.
- **VAT covers only invoices to businesses, purchases in Poland, and services bought abroad at 23%.** An invoice to a
  business in Poland is at 23% or exempt under art. 113. Not built: invoices for goods or to private persons, other
  rates, other exemptions (art. 43), goods bought abroad, credit notes from abroad, quarterly filing, and the VAT-9M of
  an exempt seller.
- **A purchase's VAT is deducted in full, by half for a car, or not at all.** Not built: dividing it between business
  and private use (art. 86 ust. 2a and 7b of the VAT act), the proportion of a seller with exempt sales too (art. 90),
  and the later adjustments (art. 90a to 91, K_44 and K_45).
- **The VAT on an invoice unpaid 90 days after its due date is not taken back** (art. 89b, K_46 and K_47). It is a duty,
  and nothing here tracks due dates. The guide says to file that month elsewhere.
- **Some invoices from Poland are named by the import and not added:** reverse charge, margin schemes, cash accounting,
  and those whose VAT can't be read as it is to be deducted. Each import names them again. Farmers' VAT RR invoices are
  not covered either.
- **Phone, energy, rent and leasing are not recognised among imported purchases.** Their VAT can be deducted in the
  month the invoice was received in or the three after it (art. 86 ust. 11). Unless the user says that a purchase is one
  of these, its VAT waits for the period to end, or for an earlier payment, which can be after those months.
- **A supplier's KSeF number is not compared with its NIP** on a purchase typed by hand.
- **A purchase typed by hand with another number, and another date or total, than its invoice has in KSeF** is imported
  beside it, as nothing shows they are the same.
- **A supplier's correction moving a line without VAT to 23% is refused when typed by hand** with its real total. It looks
  the same as an invoice settling advances that states their VAT again, which would then be deducted twice.
- **A purchase typed by hand is taken as received on the date in its KSeF number,** the day KSeF took the invoice in. One
  sent just before midnight got its number, and so was received, the day after (art. 106na ust. 3 of the VAT act).
- **A purchase answered while a JPK_V7M waits for its UPO** goes in that month, which then asks for a correction, as
  only a filed month is passed over.
- **A VAT refund is asked for only in a month's first file,** within 40 or 180 days. Those in 25 days, to the
  bank account (art. 87 ust. 6 of the VAT act) or to the VAT account (ust. 6a), the one in 60 days against security
  (ust. 5a) and one put towards other taxes are not offered. Whether a refund was paid is not recorded.
- **A service bought from a related party abroad is not marked TP in the JPK_V7M.** The Ministry's answers on JPK_VAT ask
  for the mark on such a purchase's row among the sales too. The guide says to file such a month elsewhere.
- **An invoice for services in annex 15 to the VAT act, such as construction, can't say "mechanizm podzielonej
  płatności"**, which it needs when it has VAT and is over 15,000 zł gross (art. 106e ust. 1 pkt 18a). At the 5.5%
  ryczałt rate every invoice with VAT is refused. At another rate, or while the seller's taxes are not kept here, it is
  not recognised.
- **The JST and GV markers of an invoice in KSeF always say no.** For a unit of a gmina or a member of a VAT group they
  should say yes and name the unit, or it doesn't get the invoice in KSeF.
- **A payment that came in the month of the service, before the invoice, is not stated on it** (art. 106e ust. 1a of the
  VAT act).
- **A supplier's invoice issued during a failure of KSeF is taken as received on the day of its KSeF number.** It is
  received when it in fact came, if that was earlier (art. 106nf ust. 10 of the VAT act). One entered before it has the
  number is marked BFK in the JPK_V7M, not OFF.
- **Services sold whose VAT falls due when they are invoiced are not recognised** (art. 19a ust. 5 pkt 3 and 4 of
  the VAT act), such as construction, rent, leasing, telecommunications, security, and ongoing legal or office services.
  Their VAT is put in the month billed. Only an invoice with VAT at the 5.5% rate is refused.
- **An invoice for construction issued elsewhere sends two JPK_V7M months elsewhere:** the one its przychód is in and the
  one it was issued in. Its VAT is usually in the second alone, but the 5.5% rate covers other work too. Issued more than
  30 days after the work, it is due on the 30th day (art. 19a ust. 7), which is not checked.
- **Coming back to the VAT exemption too early is refused only after a VAT registration that was used here,** with a
  JPK_V7M filed or an invoice with VAT (art. 113 ust. 11 of the VAT act). One never entered here, or taken off before
  this was checked, stops nothing. Sales with VAT issued elsewhere count towards the limit only if they are in the
  register.
- **The limit of the VAT exemption leaves out services to private persons abroad.** They are usually taxed in Poland
  (art. 28c of the VAT act) and count, but a register entry counts only where its buyer's country is Poland.
- **That limit counts services exempt under art. 43 entered in the register with a buyer in Poland.** Most should not
  count (art. 113 ust. 2 pkt 2), so an invoice can be refused too early. The register doesn't say which entries they are.
- **A price raised after a correction that lowered it has its VAT in the lowering correction's month**, also where the
  mistake was in the invoice itself, whose month it then belongs to (art. 29a ust. 17 of the VAT act). Nothing asks
  which of the two was wrong.
- **The DRA is not sent.** ZUS's web service takes only a qualified signature or a Polish e-dowód's, and Profil
  Zaufany signs only inside eZUS. Sending from here would need one of those for every DRA.
- **April's DRA has not been compared with a real one.** Its blok XII, the rozliczenie składki zdrowotnej, follows ZUS's
  guide, and the file passes ZUS's schema, but no April DRA exported from ePłatnik has confirmed it. Before you send
  it, compare it with the Overview of the year before. Check DRAs reads an April DRA by the same guide.
- **Check e-Urząd Skarbowy knows two statuses of a booked payment,** Zaksięgowana and Rozliczona, and it is not confirmed
  that the tax office uses no other. The file is refused as not booked yet if a payment counted in Ryczałt paid has
  another. The step is optional: you can compare the payments yourself.
- **A korekta of an invoice issued in another tool** can't be entered if its revenue date is before the first month's
  year. A korekta of a mistake takes the revenue date of the invoice it corrects, one for a later event the day it is
  issued.
- **A correction's number can't be changed.** If KSeF already holds another correction with it, issued in another tool,
  this one is rejected, and one drawn up again gets the same number. One accepted in KSeF demo and then edited can't be
  tested there again.
- **A correction can't change a line's unit.** It keeps the unit of the line it corrects.
- **FX differences on your own currency** (art. 24c ust. 2 pkt 3), when it is sold or spent, are not computed. They need
  the bank's records.
- **A price cut larger than the whole year's revenue** is not carried into the next year. Within the year, the rest of
  one larger than its month's revenue comes off the months after it (art. 6 ust. 1e of the ryczałt act).
- **A payment the bank converts to PLN on receipt** should use the bank's rate. Only NBP's is used, and there is no field
  for another.
- **An API token reaches the whole account.** It can't be limited to a contract or a seller, and nothing records which
  token made a change.
- **Each month takes one ryczałt and one składki payment.** A payment made in parts, or the extra from a corrected DRA,
  cannot be entered. The amount is the one worked out here, typed only for a month handled elsewhere. A free form for
  contributions was left out on purpose: a transfer entered there and on its month's page would be deducted twice, and
  no page would show it.
- **A filed JPK_EWP is not compared with its year.** Only the PIT-28 asks for a correction when the year changes.
- **A PIT-28 refund paid out to you is not recorded.** A correction filed after it states too little left to pay on the
  Overview: add the refund to it.
- **An invoice issued elsewhere is not detected.** The PIT-28 and the JPK_EWP must cover the whole year's revenue, but
  hold only what is in the register. Add such an invoice with Add entry. Both can also be produced before Earlier revenue
  in Joining mid-year is done.
- **A client's region can't be chosen.** A holiday of some regions only, such as Easter Monday in England or Good Friday
  in most of Switzerland, is labelled with them and left out of Book off, Clear days off and Fill weekdays. Northern
  Ireland is chosen as a country, so its own holidays count.
- **Holidays are what date.nager.at lists, mistakes included.** Known in December 2026: it lists Midsummer Eve, Christmas
  Eve and New Year's Eve as public holidays in Sweden, which they are not (lag 1989:253), and Scotland's 2 January 2027
  on that Saturday, not on Monday 4 January, when it is observed. Ukraine's are listed though they are working days
  under martial law (Law 2136-IX, art. 6(6)).
