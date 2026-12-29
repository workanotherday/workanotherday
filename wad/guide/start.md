# Getting started

Work Another Day is for independent contractors billed by the day, by the hour or for a fixed fee. Book your days off or
log your hours on each contract's calendar, with your holidays and your client's, and invoice each month from its last
working day.

## Setting up {#setup}

When you first log in, Work Another Day asks for your business, your first client and the contract with them, one step
at a time. **Check** shows everything you entered, and **Create** saves it. If you leave before **Create**, nothing is
kept.

- **Set up later** on **Client** or **Contract** leaves the contract for later. Add it with **Add your first contract**
  on the dashboard.
- **Set up later** on **About you** or **ZUS** leaves those details empty. Fill them in later on the seller's page.
  **Continue** on an empty **About you** does the same.

To change your business afterwards, open it in **Sellers**.

## How you work {#how-you-work}

Set up each contract for how you work:

- **By the day**: choose **Days**. Every weekday is a working day until you book it off. If the contract caps your
  working days a year, enter the cap to see how many days off you have left.
- **By the hour**: choose **Hours**, and log the hours you work each day. If the contract caps your hours a month, enter
  the cap to see how many hours you have left.
- **For a fixed fee**, or per project or item: choose **Not tracked**. The contract has only its invoices.
- **Invoiced elsewhere**, such as by an agency or your client's own system: turn off **Enable invoicing**. The contract
  keeps only its calendar, in days or hours, and its seller and buyer need only a name and a country. **Enable taxes**
  turns invoicing on for all of a seller's contracts, so put such a contract under a second seller with **Enable
  invoicing** off.

You can't switch between days and hours once a day off is booked, an hour is logged or an invoice is created.

## Working from Poland {#poland}

For a JDG on ryczałt, invoicing businesses in Poland or abroad.
If you don't have a JDG yet, see [Starting a JDG](/guide/starting-a-jdg/).

1. In setup, enter your NIP and select **Find my business**. It fills any empty fields among the business name and
   address, REGON, your name and the start date. Check them, and fill in anything missing, before you continue. A
   business registered today can be found from the next day; until then, answer **Yes** when asked whether your business
   is a JDG. You can't set up a closed business. If yours is suspended, set **Manage your taxes here?** to **No**, or
   choose a first month after you resume trading.
2. Before your first invoice, get a [KSeF token](/guide/ksef/#token). You generate it in KSeF, outside Work Another Day,
   and paste it into **KSeF token**, in setup or on the seller's page.
3. To have your taxes worked out, answer **Yes** to **Manage your taxes here?** in setup, then fill in **About you** and
   **ZUS**. Setup asks about taxes only with **Enable invoicing** on. To start later, turn on **Enable taxes** on the
   seller's page and fill in **Taxpayer**, **Home address** and **Składki**.
   - The business start date sets when ulga na start and preferencyjne składki end. If you set up **ZUS** later, no
     month shows its składki until you choose your reliefs on the seller's page.
   - If you also have [a job or a pension](/guide/taxes/#insured-elsewhere), your business may owe only the składka
     zdrowotna.
   - Months before your **First month in Work Another Day** are not listed as due. Pay and file their składki and
     ryczałt as you did before. If your business ran before your first month, bring over what you kept elsewhere in
     [Joining mid-year](/guide/taxes/#joining), which the dashboard links to.
   - If you are an active VAT payer, set [VAT](/guide/taxes/#vat) on the seller's page.
4. Each contract has its own **Ryczałt rate**, set by the [PKWiU of the service](/guide/taxes/#month-by-month). Setup
   asks it for your first contract. Set it on any other contract before its first invoice. It starts at 12%. If you turn
   on **Enable taxes** after invoicing, check each contract's rate straight away: its earlier invoices are taxed at it.

<div class="on-demo" markdown>

On the demo, **Find my business** fills in made-up details.

</div>

After each year, the [PIT-28](/guide/taxes/#pit-28) is due by 30 April, with [JPK_EWP](/guide/taxes/#jpk-ewp) once you
have to file it, both sent from the year's tabs, and the April DRA settles the year's składka zdrowotna. All the dates
are in [Taxes](/guide/taxes/#dates).

Not covered:

- Invoices for goods, invoices to private persons, ones with a [VAT rate](/guide/invoices/#vat) other than 23%, and ones
  with 23% VAT at the 5.5% ryczałt rate (construction, manufacturing, and road haulage in vehicles that carry over
  2 tonnes). Issue them elsewhere and [add them to your register](/guide/taxes/#register).

For what Taxes leaves out, see [Not covered](/guide/taxes/#not-covered).

## Working from another country {#elsewhere}

- You issue each invoice with **Mark as issued**.
- Work Another Day adds no VAT: an invoice shows VAT 0.00. Put any statement your country requires, such as a reverse
  charge, in the invoice's **Note**.
- An issued invoice can't be changed, deleted or corrected. Check the draft before you mark it as issued. To correct a
  mistake, use another tool.
- Taxes are not worked out.

## Each month {#each-month}

From the month's last day, each contract's card on the dashboard shows the next step.

1. **Create invoice**. It bills the days worked or the hours logged at the contract's rate. If the contract's time is
   not tracked, it copies the last invoice's lines.
2. Check the draft, then issue it. From Poland to a business, **Send to KSeF** by the 15th of the next month. Otherwise,
   **Mark as issued**.
3. Under **Email to buyer**, **Send** emails the PDF to the buyer. If there is no such step, download
   the PDF and send it yourself.
4. From Poland with **Enable taxes** on, by the 20th: on the month's page, file the DRA, then pay the składki and the
   ryczałt, and record each. Issue the month's invoices first: only issued invoices count.
5. From Poland, when the buyer pays, record the day the money reached your account under **Paid on**. An invoice in
   another currency then gives an [FX difference](/guide/invoices/#payments), which counts in the przychód of the month
   the money arrived.

## What the countries decide {#countries}

The seller's country sets the home holidays. A seller in Poland also gets [KSeF](/guide/ksef/),
[przychód in PLN](/guide/invoices/#pln) and [Taxes](/guide/taxes/).

The buyer's country sets:

- the client holidays;
- the [currency](/guide/contracts/#rate) a new contract starts in;
- for a seller in Poland, the [VAT](/guide/invoices/#vat) on the invoice.

## Switches {#switches}

- **Enable invoicing** on a seller: when it is off, the seller is only a name and a country, and none of its contracts
  is invoiced.
- **Enable invoicing** on a contract: when it is off, the contract is not invoiced.
- **Email invoices** on a contract: when it is off, its invoices have no **Email to buyer** step.
- **Enable taxes** on a seller: when it is on, the seller gets Taxes, and invoicing is turned on for all its contracts.
  Only invoices issued in Work Another Day and entries you add to the register count towards your taxes.
