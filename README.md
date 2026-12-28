# Work Another Day

A web application for independent contractors who bill by the day, by the hour or for a fixed fee. Book your days off or
log your hours on a calendar with your holidays and your client's, and invoice each month from its last working day.

For a sole trader in Poland (JDG) taxed on ryczałt it also:

- sends invoices to KSeF, Poland's e-invoicing system, and emails them to the buyer
- converts revenue to PLN at NBP's rates and keeps the revenue register
- works out each month's ryczałt and ZUS contributions, with the account numbers to pay them to
- imports an active VAT payer's purchases from KSeF, to deduct their VAT
- files JPK_EWP, PIT-28, VAT-UE and, for an active VAT payer, JPK_V7M with the Ministry of Finance

A contractor in another country can use the calendar and the invoices. The interface is in English, with the Polish
names of taxes and forms.

This repository holds the core of the application behind <https://workanother.day/>.

## What it does not do

- Skala and liniowy: ryczałt is the only tax form.
- Invoices from a seller in Poland for goods, to private persons, or with a VAT rate other than 23%.
- Sending ZUS documents: it makes the DRA as a file, which you import and sign in ZUS's own system.
- A year with the business suspended.
- Goods an active VAT payer buys abroad, and services it buys there at another rate than 23%.

The rest is in [known gaps](docs/known-gaps.md).

## Running it locally

You need [uv](https://docs.astral.sh/uv/), Python 3.14, [watchexec](https://github.com/watchexec/watchexec) and the
[Tailwind CSS CLI](https://tailwindcss.com/blog/standalone-cli).

```bash
WAD_FAKE_SUBMISSIONS=1 make run   # the application and the demo, reloading on changes
```

The application is at <http://localhost:7271/>, with sample data: log in as `dev@example.com` with the password `dev`.
The demo, an instance for others to try the application on, is at <http://127.0.0.1:7272/>.

With `WAD_FAKE_SUBMISSIONS=1`, KSeF and the tax offices' systems are fakes, which you control at `/fake/`. Without
it, the application talks to their test environments.

```bash
make setup   # once: install the dependencies, Chromium for the browser tests and the commit hooks
make test    # run the tests
make format  # fix and format the code
make lint    # check the code, the types and the workflows
make clean   # delete the local databases and everything else make run made
```

`make` lists the rest.

More is in [running-locally.md](docs/running-locally.md).

## Hosting it

It runs as one container with a SQLite database on a volume, behind a proxy that provides HTTPS. The image is published
as `ghcr.io/workanotherday/workanotherday`, and [compose.yaml](compose.yaml) runs it.
[configuration.md](docs/configuration.md#running-the-image) has the steps, the settings and how to back up the
database. You choose whether it sends invoices and returns for real or to the test environments, and it does not start
until you have.

Law changes and the bank link of <https://workanother.day/> are not part of it.
[Moving an account here](docs/configuration.md#moving-an-account-here) says how to bring your account from there to your
own instance.

## Documentation

The code, its comments and the user guide say how the application works. The rest is in `docs/`:

| File                                          | What it covers                                                   |
| --------------------------------------------- | ---------------------------------------------------------------- |
| [running-locally.md](docs/running-locally.md) | Seeded accounts, the fakes, the local demo, mail                 |
| [configuration.md](docs/configuration.md)     | Environment variables, running the image, backups, error reports |
| [known-gaps.md](docs/known-gaps.md)           | What it does not do                                              |
| [design.md](docs/design.md)                   | The rules for building a screen                                  |
| [addons.md](docs/addons.md)                   | What an add-on is, and how to write one                          |
| [teryt.md](docs/teryt.md)                     | Where the lists of Polish places come from                       |

## License

Work Another Day is under the [MIT license](LICENSE). The files it includes from others keep their own terms:

- **IBM Plex**, in `static/fonts/`: [SIL Open Font License 1.1](static/fonts/OFL.txt)
- **htmx**, in `static/vendor/`: [Zero-Clause BSD](static/vendor/HTMX-LICENSE.txt)
- **Lucide's icons**: [ISC](wad/templatetags/LUCIDE-LICENSE.txt)
- **Polish places**, in `wad/teryt.json.xz`: [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Źródło: GUS,
  rejestr TERYT, stan na 2026-12-02. [teryt.md](docs/teryt.md) says what was changed.
- **Schemas**, in `wad/schemas/`: official documents of the Ministry of Finance and ZUS, except
  `xmldsig-core-schema.xsd`, which is the W3C's, under the W3C Software License
