# Invoices

## Creating an invoice {#creating}

A month can be invoiced from its last working day: the last weekday not booked off or, on a contract in hours, the last
weekday or a later day with hours logged. If the contract's time is not tracked, it is the last weekday.

These invoices wait for the last day of the month, or of the contract if it ends first:

- to a buyer in Poland, if it has VAT or is in another currency;
- if your taxes are kept in Work Another Day, to a buyer in another EU country, and any invoice if you are an active
  VAT payer. Their VAT-UE or JPK_V7M can't include one issued earlier.

The invoice bills the part of the month inside the contract, for the days worked or the hours logged, at the contract's
rate. The note, the bank account and the payment terms are copied from the contract's last invoice.

Each line's description is copied from the contract's last invoice too. A month written as "November 2026" becomes the
month you invoice, unless a day comes before it. On a contract's first invoice, enter the description: your przychód
register repeats it.

If the contract's time is not tracked, the last invoice's lines are copied whole, with their quantities, units and
prices.

Each line has its own unit: day, hour, month or item. The first line starts in the contract's unit, or as an item
if its time is not tracked. A line you add starts as an item.

A draft is updated when you change its seller's or buyer's details.

![A draft's page: the NOT ISSUED document and the steps beside it](screenshot:invoice-draft)

## Numbers {#numbers}

- `YYYYMM-n`, where YYYYMM is the month billed, not the month issued: October's invoice issued on 2 November is
  202610-1.
- One series for all your contracts and sellers.
- A number can be changed while it is a draft, to any you have not used.
- Deleting the latest draft frees its number; deleting an earlier one leaves a gap.
- A correction is `YYYYMM-KOR-n`, in the month of the invoice it corrects.

## Issuing {#issuing}

- A seller in Poland issues an invoice by sending it to [KSeF](/guide/ksef/).
- Any other seller issues it with **Mark as issued**.
- An invoice must be dated the day it is issued. If a draft has an earlier date, edit it and save it with today's date.

You can't change or delete an issued invoice. A seller in Poland fixes it with a [correction](#corrections). Any other
seller can't correct it in Work Another Day.

A seller in Poland must issue an invoice by the 15th of the month after the one billed (art. 106i ust. 1 of the
[VAT act](https://eli.gov.pl/eli/DU/2026/1263)). A VAT-exempt sale in Poland needs one only if the buyer asks for it
(art. 106b ust. 2 and 3).

## VAT {#vat}

Services to businesses abroad are taxed in the buyer's country (art. 28b): the invoice carries no Polish VAT and says
**odwrotne obciążenie** (art. 106e ust. 1 pkt 18).

For a business in Poland, enter its NIP as the buyer's **Tax number**. The invoice follows **VAT** on your seller's page:

- **VAT-exempt**: the invoice has no VAT. It says **zwolnienie z VAT** and names the provision (pkt 19). It can't be
  issued if it takes your sales over the [limit](/guide/starting-a-jdg/#vat-limit).
- **Active VAT payer**: 23% VAT (stawka podstawowa) is added to your price. In another currency, the invoice states the
  VAT in PLN too. An invoice for a period that ended before your registration is still exempt.

Work Another Day invoices services only. For goods, for a service to a private person, which is usually taxed in Poland
(art. 28c), for another VAT rate, or for a service exempt under art. 43, such as medical care or some teaching, use
another tool. Then [add the invoice to your register](/guide/taxes/#register).

- If you supply services to businesses in other EU countries,
  [register as a VAT-UE taxpayer](https://www.biznes.gov.pl/pl/portal/ou305) and file a
  [VAT-UE](/guide/taxes/#vat-ue) for each month with such services, even if you are exempt from VAT. Work Another Day
  produces the VAT-UE from your invoices; the registration is up to you.
- If you are an active VAT payer, your invoices to buyers abroad are the same. Each month's
  [JPK_V7M](/guide/taxes/#vat) lists them.
- When you save a buyer in another EU country, their VAT number is checked in
  [VIES](https://ec.europa.eu/taxation_customs/vies/). If it is **Not valid**, check the number with the buyer: a VAT-UE
  return needs a valid one. If it is **No answer**, save the buyer again later.
- [Services supplied abroad](https://www.biznes.gov.pl/pl/portal/00272) do not count towards the limit of the VAT
  exemption (art. 113).
- The **Note** is printed on the invoice. Put any other legal basis there.

<div class="on-demo" markdown>

On the demo, VAT numbers starting with 999 show as **Not valid**. All others show as **Valid**.

</div>

## Przychód in PLN {#pln}

An invoice of a seller in Poland in another currency is restated in złote:

- przychód arises on the last day of the period billed (art. 14 ust. 1e of the
  [PIT act](https://eli.gov.pl/eli/DU/2026/592));
- at the [NBP table A](https://nbp.pl/statystyka-i-sprawozdawczosc/kursy/tabela-a/) rate of the last working day before
  it (art. 11a ust. 1).

The rate is printed only on an invoice with VAT. Until NBP publishes it, the invoice's page shows **No NBP rate yet**. A
payment without its rate shows the same.

## Payments {#payments}

A seller in Poland records one **Paid on** date for an invoice: the day the whole amount reached your account. Payments
in instalments are not tracked. Recording another date replaces the first.

A business in Poland may pay by split payment (mechanizm podzielonej płatności): the VAT then goes to your VAT account.
Record the invoice as paid in full.

For a seller in Poland, the payment of an invoice in another currency gives an FX (foreign exchange) difference (art. 24c
of the PIT act). It is the invoice's total without VAT, after any corrections, at the NBP rate of the last working day
before that day, less its przychód after corrections (the **After corrections** figure on the invoice's page, where it
has any). A gain adds to the year's przychód and a loss reduces it, both on the day of the payment. If the payment
arrives before the period billed ends, both count on the period's last day.

![The Przychód in PLN card after a payment: both rates and the FX difference](screenshot:invoice-pln)

## Emailing {#email}

<div class="with-email" markdown>

With **Email invoices** on, an issued invoice's page has an **Email to buyer** step. **Send** emails the PDF to the
buyer under the seller's name, and replies go to the seller's email.

The step shows when the email was sent, not whether the buyer has read it.

</div>

<div class="without-email" markdown>

Email is not available on this site. Download each invoice's PDF and send it to the buyer yourself.

</div>

<div class="with-email with-email-limit" markdown>

There is a daily limit on emails, invoices and reminders together. If you reach it, try again the next day.

</div>

<div class="with-email with-email-limit with-support" markdown>

For a higher limit, write to {{ support }}.

</div>

## Payment reminders {#reminders}

<div class="with-email" markdown>

If an invoice is overdue and you have not recorded its payment, **Remind buyer** in its **Payment** step emails the
buyer a reminder with the PDF and any corrections of it attached. It is sent the way the invoice is, so it needs **Email invoices** on. The bell's
line for the invoice has **Remind buyer** too.

Reminders are sent only when you press the button. Each one sent is listed in the **Payment** step. To change the
reminder's wording, edit **Reminder email** on the contract.

</div>

<div class="without-email" markdown>

Email is not available on this site, so remind the buyer yourself.

</div>

## Corrections {#corrections}

A seller in Poland fixes an issued invoice with a correction.

- A correction shows each line before and after. To cancel the invoice, withdraw every line.
- If an invoice already has a correction, correct that correction instead.
- A correction to a private person can't be issued here. Issue it elsewhere, then
  [add it to your register](/guide/taxes/#register).

The month a correction counts in depends on its cause (art. 14 ust. 1m of the PIT act):

- a mistake: the corrected invoice's month;
- a later event, such as a discount or work returned: the month of the correction's issue date. That date is the day
  you last saved the draft. To change it, edit the draft and save it again.

The VAT of an invoice with 23% VAT can count in another month than its przychód (art. 29a ust. 13 and 17 of the VAT act):

| The correction                               | Przychód counts in            | VAT counts in                 |
| -------------------------------------------- | ----------------------------- | ----------------------------- |
| Lowers the price because of a mistake        | The corrected invoice's month | The month of the issue date   |
| Lowers the price because of a later event    | The month of the issue date   | The month of the issue date   |
| Raises the price because of a mistake        | The corrected invoice's month | The corrected invoice's month |
| Raises the price because of a later event    | The month of the issue date   | The month of the event        |

For the last one, file the JPK_V7M for the month of the issue date and for the month of the event
[elsewhere](/guide/taxes/#not-covered).

If an earlier correction lowered the price by mistake and you raise it again, the VAT counts in that correction's month.
If the mistake was in the invoice itself, the VAT belongs to the invoice's month: file the JPK_V7M for both months
elsewhere.
