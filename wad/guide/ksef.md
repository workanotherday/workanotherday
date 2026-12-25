# KSeF

Krajowy System e-Faktur, the national e-invoicing system. An invoice sent there gets a KSeF number, and is issued once
KSeF accepts it.

## Who must use it {#who}

- Every business established in Poland,
  [from 1 April 2026](https://ksef.podatki.gov.pl/informacje-ogolne-ksef-20/zakres-obowiazkowego-ksef/), for invoices to
  other businesses, abroad included.
- Not for invoices to private persons (art. 106ga ust. 2 pkt 4 of the
  [VAT act](https://eli.gov.pl/eli/DU/2026/1263)).
- Until the end of 2026,
  [a month's invoices up to 10&nbsp;000&nbsp;zł gross](https://ksef.podatki.gov.pl/ponizej-10-000-zl/) may stay outside
  it. Work Another Day sends them all.
- Penalties for an invoice issued outside it apply
  [from 1 January 2028](https://eli.gov.pl/eli/DU/2026/1745).

## The token {#token}

<div class="on-demo" markdown>

On the demo, your seller already has a token, and any token works. To see your invoices in KSeF's test environment, log
in to [its Aplikacja Podatnika](https://ap-test.ksef.mf.gov.pl/) with test authentication for your seller's NIP,
generate a token, and enter it on the seller.

</div>

Work Another Day sends invoices under your NIP with a KSeF token. With the same token, it
[imports the invoices](/guide/taxes/#earlier) you issued before your first month in Work Another Day and, for an active
VAT payer, [those of your suppliers](/guide/taxes/#vat-purchases).

1. Log in to [Aplikacja Podatnika KSeF](https://ap.ksef.mf.gov.pl/) with Profil Zaufany, a qualified signature or your
   bank's login.
2. Generate a token with two permissions, **Wystawianie faktur** and **Przeglądanie faktur**, as
   [the KSeF handbook](https://ksef.podatki.gov.pl/media/cq3laefg/podrecznik-ksef-2-0-cz-i-rozpoczecie-korzystania-z-ksef.pdf)
   shows.
3. Copy the token straight away: KSeF shows it only once. Paste it into **KSeF token** on the seller's page.

A token with only **Wystawianie faktur** sends invoices but can't import them. To import, generate a token with both
and enter it on the seller's page. Until you do, the old token keeps sending. A token you save in Joining mid-year is
checked straight away, and the step says if it can only send.

The token is saved encrypted with your password. A password reset deletes it. To stop Work Another Day sending and
reading invoices, revoke the token in KSeF.

## Sending {#sending}

- Every invoice of a seller in Poland is issued by sending it to KSeF. Work Another Day
  [can't issue its invoices to private persons](/guide/invoices/#vat).
- For a business in the EU, enter the VAT number without the country's prefix. If a business outside the EU has no tax
  number, leave **Tax number** empty.
- An invoice must be dated the day it is sent. If a draft has an earlier date, edit it and save it with today's date.
- If KSeF cannot be reached, the invoice stays a draft. Send it later.
- If KSeF rejects it, its reason is shown. Edit the invoice and send it again. If the reason was not the invoice, save it
  unchanged.
- KSeF takes each number once. If it already has a different invoice with the same number, change the number and send the
  invoice again.
- If your token can't read the invoice KSeF has, enter [one that can](#token) on the seller's page. Then save your invoice
  unchanged and send it again the same day. If it is the invoice KSeF has, it becomes accepted.

![An accepted invoice: its KSeF number, and the steps left](screenshot:ksef-accepted)

## Buyers abroad {#abroad}

KSeF does not deliver invoices: a buyer in Poland reads them in KSeF. A buyer abroad gets the PDF by email, from Work
Another Day or from you (art. 106gb ust. 4).

An accepted invoice's PDF carries its KSeF number and a link to check it in KSeF (art. 106gb ust. 5). Anyone with the
link can open the invoice.

<div class="off-demo" markdown>

## Trying it out {#demo}

**Test in KSeF demo** sends a draft to KSeF's demo, where invoices have no legal effect. The draft stays a draft.
A buyer in Poland can see the test invoice in KSeF demo.

If you edit a draft you have tested, change its number to test it again: KSeF takes each number once. A
correction's number can't be changed, so once accepted there, an edited correction can't be tested again.

You need a token from [the demo's Aplikacja Podatnika](https://ap-demo.ksef.mf.gov.pl/). Enter it each time: it is not
saved.

</div>
