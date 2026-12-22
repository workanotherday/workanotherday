# Design guidelines

The rules for building a screen. How each component looks is in `assets/tailwind.css`, whose comments say why, and on
`/design/`, which draws every component in every state (in development, no login needed). Look there first, and change
both together.

Use the component's class. Never draw a button, field, select or notice from utilities: the tests fail the build.

## Principles

- **Petrol means pressable**: the primary button, the page you are on, a selected option, the focus ring. The one
  exception is a wizard's info box.
- **Loud colour means it needs you.** Late, rejected and due are coloured. Paid, issued and done are quiet.
- **Red means it deletes, failed or is late.** Never an ordinary amount owed.
- **A chip marks what is not the usual.** A state every row or every visit shows gets none.
- **A heading stands alone**, with no small-caps label above it repeating the page or section.
- **Fewer boxes.** Part short items by spacing or a rule, not a card each.
- **A disabled control says why**, in a `.reason` line under it. A tip on hover never reaches a phone or a keyboard.
  Hide a control that nothing the user does can enable.
- **Light theme only.** Desktop first, and every page works at 390 pixels wide.

## A page

From the top: the title, the notices (`_notices.html`), a form's error summary (`_error_summary.html`), the cards.
Actions for the whole page sit at the right of the title row. A form's buttons sit under its last card, left-aligned,
the primary first. No breadcrumbs: the sidebar is the way back.

Font sizes: 28px page title, 21px guide section, 20px a card's main figure, 18px dialog title, 15px card title and tab,
14px body, 13px dense, 12px small, 11px column label. The calendar's headline figure is 40px.

## Controls

- **Buttons**: `btn-primary` for what the page was opened for, at most one in a row. `btn-secondary` for anything else.
  `btn-danger` only for what deletes, clears or resets. A link that acts as a button takes a button's classes.
- **Choices**: `.segmented` for two to four, `<select data-dropdown>` for a list, `.check` for a checkbox.
- **Fields**: a required one has a red `*`. A `.field-note` says in one short line what to do. A `{% hint %}` explains
  to a reader who asks, and never repeats what the controls say.
- A value the application works out is text with a copy button, never a greyed field.
- **Tables**: in a card, full width. Labels are `.label`, numbers align right, an amount in a column is in `.amount`. On
  a phone a table scrolls sideways inside its card. The invoice document's lines instead stack where its card is narrow,
  so the amount is always in view.
- Put `data-unmarked` on a name somebody typed, or the glossary's terms are marked in it: a buyer called RSA is not the
  ZUS report.

## Building a screen

- The Content-Security-Policy allows no inline script. Ask for behaviour with a `data-` attribute that
  `static/js/ui.js` acts on. A script in a page needs `{% csp_nonce_attr %}`.
- Ask before anything is deleted, cleared or replaced, naming what goes: a `_confirm.html` dialog, `data-confirm` on a
  form, or `hx-confirm` on an htmx request.
- The server checks fields on Save, and every form has `novalidate`. A page form comes back with `errors`
  (`wad/templatetags/feedback.py`). A form sent with fetch, as in a dialog, gets `{"errors": {...}}` for
  `feedback.showFieldErrors`.

What an action says back (`wad/feedback.py`):

| Outcome                                  | Shown as                                   |
| ---------------------------------------- | ------------------------------------------ |
| Fields refused                           | Field errors, and the summary on a page    |
| Done, and the next page shows it         | Nothing                                    |
| Done, and the next page does not show it | `toast`                                    |
| Done, with what to do next               | `notice`                                   |
| Refused or failed                        | `refuse`, on the page it was pressed on    |
| A change saved as you go, refused        | `refused_change`                           |

## Formats and words

- **Amounts**: `EUR 12 345.00`, the currency and then the `money` filter's figure, inside an element with `.money`. A
  sign follows the currency: `PLN -51.25`. Never coloured by the sign: a loss is neither wrong nor done.
- **Invoice numbers and codes**: `.figures`.
- **Dates**: `20 Nov`, or `20 Nov 2025` when the year is not this one (the `short_date` filter). `20 November 2026` on
  documents and in titles. `November 2026` for a month.
- **Polish terms**: the official Polish name for a statutory term, English for everything else.
- A button is a verb and a thing ("Download summary"). A dialog's title names the action ("Record payment"). Only a
  wizard's info box uses full sentences: what to do, then how.

## Gaps

- Templates write `red-600` and the like directly, set font sizes by hand, and draw tables without a class.
- The login, sign-up and two-factor pages have 24px titles.
- Most dates are not printed through `short_date` yet, and date fields show the browser's own format.
- The invoice page and Settings are wider than a 390-pixel screen.
