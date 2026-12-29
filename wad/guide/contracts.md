# Contracts and days off

## Tracking time {#tracking}

- **Days**: every weekday of the contract is a working day unless you book it off.
- **Hours**: you log the hours worked on any day, weekends and holidays included.
- **Not tracked**: for a fixed fee, or work billed per project or per item. The contract has no calendar, rate or limit,
  only its [invoices](/guide/invoices/#creating).

The rate uses the same unit: per day or per hour. You can't switch between days and hours once a day off is booked, an
hour is logged or an invoice is created. You can switch to **Not tracked** until a day off is booked or an hour is
logged; the rate and the limit are then removed.

**Hours in a working day** is the length of a day off. A half day off is half of it, rounded down, so use an even
number. On a contract in hours, it is also what **Fill weekdays** logs on each day. You can't change it once a day off is
booked.

If you change a contract's dates, days off and hours outside the new dates are kept but don't count.

## The limit {#limit}

**Max working days a year** applies to each calendar year. Your days off are the year's weekdays minus the limit.
Unused days off do not carry over into the next year.

If you started using Work Another Day partway through the contract, book off the days you have already taken. They
then count against the limit.

A year the contract covers only in part gets a share of the limit by whole months, rounded down. For example, 216 days
a year from 1 March gives 216 &times; 10&nbsp;/&nbsp;12 = 180.

**Max hours a month** applies in full to every calendar month, including a month the contract covers only in part.

![A year of the calendar: the days off left, a booked day, a half day, a holiday and a holiday in both countries](screenshot:contract-calendar-year)

## Public holidays {#holidays}

Home holidays are the seller's country's [public holidays](https://date.nager.at), client holidays the buyer's. A
holiday is a working day until you book it off, and then it counts against your days off like any other day.

**Book off** and **Clear days off** take a set of holidays at once: home, client, those in both countries, or those in
either. They also change past days, except in months you have already invoiced. A draft invoice does not count as
invoiced.

A holiday of only some regions, such as one German state, is marked "regional". A day off only for schools, banks or
public offices is marked "not a public holiday". Both stay on the calendar, but **Book off**, **Clear days off** and
**Fill weekdays** do not count them as holidays. If your client is closed on such a day, book it off yourself.
**Compare holidays** lists the regions.

Ukraine's public holidays are ordinary working days while martial law lasts.

## In your calendar app {#calendar-app}

On a contract in days, **Export as .ics** downloads its days off as a file. To keep your calendar app up to date
instead, [subscribe to your calendar](/guide/account/#calendar).

## Logging hours {#hours}

- Hours are rounded to the nearest half hour. A comma works as the decimal point.
- **Fill weekdays** fills the month's empty weekdays up to today, leaving out the nationwide public holidays of either
  country.

![A month in hours: the week totals, the month against its limit, and Fill weekdays](screenshot:contract-calendar-hours)

## Rate and currency {#rate}

The rate is copied onto each invoice when it is made, so a new rate applies from the next month to be invoiced. A new
contract starts in the buyer's currency. If you fill it in from a PDF before you choose a buyer or a currency, it starts
in the currency the PDF states, if any.

## Invoice email {#invoice-email}

The subject and the message of the invoice email and of the [reminder email](/guide/invoices/#reminders) can use
these placeholders:

<table>
    <tbody>
        <tr><td><code>{number}</code></td><td>The invoice's number</td></tr>
        <tr><td><code>{period}</code></td><td>The month it bills</td></tr>
        <tr><td><code>{issue_date}</code>, <code>{due_date}</code></td><td>Its dates</td></tr>
        <tr><td><code>{seller_name}</code>, <code>{buyer_name}</code></td><td>The parties</td></tr>
        <tr><td><code>{corrected_number}</code></td><td>For a correction, the invoice it corrects. Not in the reminder email</td></tr>
    </tbody>
</table>

## Today {#today}

Today is the date in Poland, wherever you are. It decides which days **Fill weekdays** reaches.
