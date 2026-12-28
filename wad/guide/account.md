# Your account and privacy

## Password {#password}

<div class="with-email" markdown>

If you forget your password, select **Forgot password?** on the login page. Enter your email and you'll be sent a link
to set a new password. Each link works once and is valid for 3 days.

If no email arrives, check your spam folder.

</div>

<div class="without-email" markdown>

If you forget your password, select **Forgot password?** on the login page and enter your email. Then ask the person who
runs this site for the link to set a new password. Each link works once and is valid for 3 days.

</div>

<div class="without-email with-support" markdown>

To ask for it, write to {{ support }}.

</div>

<div class="with-email with-support" markdown>

If it is not there, write to {{ support }}.

</div>

Setting a new password from a reset link deletes your [KSeF tokens](/guide/ksef/#token), API tokens and calendar
address, and disconnects your AI assistants. Enter the KSeF tokens again on each seller's page. Changing your password
in Settings disconnects only the assistants that connected by logging in.

## Two-factor authentication {#two-factor}

Two-factor authentication asks for a second step after your password: a code from an authenticator app on your phone, or
a touch of a security key. You can use any authenticator app, such as [Aegis](https://getaegis.app),
[Ente Auth](https://ente.io/auth), Google Authenticator or Microsoft Authenticator, and any FIDO2 security key, such as
a YubiKey. You can use the app, one or more keys, or both.

- Setting it up gives you 10 recovery codes. Keep them somewhere other than your phone and your keys.
- If you lose your phone or your key, enter a recovery code instead. Each recovery code works once.
- If you get a new phone, select **Replace** in Settings to set up the app on it. Your recovery codes keep working.
- To add a security key, select **Add key** in Settings, then touch the key when your browser asks.

<div class="with-support" markdown>

If you lose your phone, your keys and your recovery codes, write to {{ support }}. Two-factor authentication is removed
once you show that the account's email address is yours.

</div>

![Setting up two-factor authentication: the QR code and the key](screenshot:account-two-factor)

## AI assistants {#assistants}

An AI assistant connects to your account by logging in or with an API token.
[AI assistants](/guide/assistants/#connecting) shows how.

When you connect an assistant or create a token, choose its access:

- **Read**: the assistant can read your records but can't change anything.
- **Read and change**: the assistant can also make the changes listed in [Tools](/guide/assistants/#tools). It can't
  issue invoices or send anything.

To change an assistant's access, disconnect it in Settings and connect it again.

- An assistant you don't use for 90 days is disconnected.
- A new password disconnects the assistants that connected by logging in.
- Up to 600 requests an hour from all your assistants together.

### API tokens {#api-tokens}

To change a token's access, remove it and create another.

- A token is shown only once, when you create it. Create one per assistant, and remove it when the assistant no longer
  needs it.
- A token can't be used to log in to the site.

## Calendar subscription {#calendar}

- **Days off**: from all your contracts.
- **Tax dates**: each month's ryczałt, składki and DRA with their amounts, its VAT-UE, JPK_V7M and VAT, the PIT-28 and
  what it leaves to pay, JPK_EWP, the rozliczenie składki zdrowotnej, the ZUS forms to file when your składki change, and
  the time to apply for wakacje składkowe.
{{ addons account-calendar }}

The calendar has no reminders. Set them up in your calendar app. The bell lists what is due: see
[Notifications](#notifications).

The address is shown only once, when you create or reset it. To get it again, reset it.

Anyone with the address can read the calendar. If someone else gets it, select **Reset address** in Settings. The old
address stops working.

Subscribe to the address in your calendar app, such as
[Google Calendar](https://support.google.com/calendar/answer/37100),
[Apple Calendar](https://support.apple.com/guide/calendar/subscribe-to-calendars-icl1022/mac) or
[Outlook](https://support.microsoft.com/office/cff1429c-5af6-41ec-a5b4-74f2c278e98c). How soon a change shows depends on
the app.

## Notifications {#notifications}

The bell at the top of every page lists what to do next:

- the ryczałt, składki and DRA for a month, from 5 days before they are due;
- a month's VAT-UE, JPK_V7M and VAT, from 5 days before they are due;
- the VAT-UEK, or the correction of a JPK_V7M, as soon as a month you filed changes;
- the correction of a PIT-28, as soon as a year you filed changes;
- the PIT-28 and the JPK_EWP (from tax year 2027, or 2026 for [some VAT payers](/guide/taxes/#jpk-ewp)), from 5 days before 30 April;
- what the PIT-28 you filed leaves to pay, from 5 days before it is due;
- last year's rozliczenie składki zdrowotnej, if you have to pay, from 5 days before 20 May until the end of the year;
- the ZUS forms to file when ulga na start or preferencyjne składki end, or a job or a pension starts or ends, from the
  day your składki change;
- the [limit of the VAT exemption](/guide/starting-a-jdg/#vat-limit), once you have used 80% of it and once you go over it;
- an overdue invoice;
- last month's invoice, or an ended contract's last one, until you issue it;
{{ addons account-bell }}
- an invoice KSeF rejected.

A line goes once you record the payment, the DRA, the filing or your VAT registration, or issue or resend the invoice.
{{ addons account-bell-gone }}
A date you miss stays, marked late.

The number on the bell counts new lines. It clears when you open the bell.

Quarterly ryczałt and a suspended business are not supported: the bell still lists every month.

<div class="with-email off-demo" markdown>

## Email reminders {#email-reminders}

You get an email reminder for:

- tax dates, 5 days before, with the amounts to pay;
- the ZUS forms to file when your składki change, on the day they change;
{{ addons account-emails }}
- overdue invoices, the day after the due date.

Reminders go to the email address you log in with. Each reminder is sent once.

To stop these emails, untick them under **Email reminders** in Settings.

</div>

## Export {#export}

One zip of everything in your account:

- `invoices/`: every invoice as a PDF, drafts included, and as sent to KSeF, with its UPO;
- `filings/`: every JPK_EWP, with its UPO;
- `purchases/`: the PDF of every purchase that has one;
- `tax_returns/`: every PIT-28 produced here, with its UPO, and the UPOs of those filed elsewhere;
- `vat_ue/`: every VAT-UE and VAT-UEK produced here, with its UPO;
- `jpk_v7m/`: every JPK_V7M produced here, with its UPO;
- `records.json`: sellers, buyers, contracts, days off and hours, invoices, payments, and your email reminder and
  calendar choices{{ addons account-export-records }}.

Left out: KSeF and API tokens, the calendar address, and two-factor authentication.

The [export format](/export-format/) describes each file. To move your account to an instance you run yourself, follow
[Moving an account here](https://github.com/workanotherday/workanotherday/blob/main/docs/configuration.md#moving-an-account-here).

## Deleting your account {#deleting}

Everything in your account is deleted from the site at once.

<div class="off-demo" markdown>

{{ addons account-deleting }}
Invoices sent to KSeF stay in KSeF.

You must keep your tax records for five years from the end of the year the tax was due, so
[download the export](#export) first. It has no copies of your DRAs:
[keep those from ePłatnik](/guide/taxes/#dra).

</div>

<div class="on-demo" markdown>

What you sent to KSeF's test environment stays there.

</div>

## Who can read your records {#privacy}

<div class="off-demo" markdown>

- You. Other accounts cannot see your records.
- The site's operator, who can technically read your records. KSeF tokens are encrypted with your password.
- KSeF and the Ministry of Finance: what you send them.
- VIES (European Commission): your EU buyers' VAT numbers.
- A buyer: the invoices emailed to them.
- An AI assistant you connect, and the company that runs it: what the assistant reads.
- A calendar app with your calendar address: your days off and tax dates{{ addons account-calendar-read }}.

</div>

<div class="on-demo" markdown>

- You. Other accounts cannot see your records.
- The site's operator, who can technically read your records. KSeF tokens are encrypted with your password.
- Anyone who logs in to KSeF's test environment with your seller's NIP: the invoices you sent there.
- An AI assistant you connect, and the company that runs it: what the assistant reads.
- A calendar app with your calendar address: your days off and tax dates{{ addons account-calendar-read }}.

</div>

{{ addons account-privacy }}
