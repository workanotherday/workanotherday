# Running it locally

The [README](../README.md) has the first steps, and `make` lists every command. The Tailwind CSS CLI has to be the
version named in the first line of `static/css/output.css`.

To run `uv run manage.py` yourself, export `WAD_DEBUG=1`, as `make` does. Without it, the application needs the
settings of a [deployed instance](configuration.md).

Run `make setup` again when Playwright is updated: each version needs its own Chromium. On Debian and Ubuntu,
`uv run playwright install-deps chromium` installs the system libraries it needs.

## Accounts

Every account has the password `dev`:

| Account | What it is for |
| --- | --- |
| `dev@example.com` | Staff, with two years of history, and two more sellers with a client in Poland: one exempt from VAT, one an active VAT payer. Its MCP token is `dev` |
| `nl@example.com` | A business in the Netherlands, so no taxes. Its MCP token is `nl` |
| `new@example.com` | Nothing in it |
| `twofactor@example.com` | Two-factor login. Get a code with `oathtool --totp -b WADSEEDTWOFACTORWADSEEDTWOFACTOR` |
| `agnieszka@`, `tomasz@`, `kasia@`, `pawel@`, `ola@example.com` | Businesses that join mid-year. `make seed` says what each is for. They have a history only with the fakes on and a date from June to December |

`invited@example.com` has an invitation to sign up with. `expired@example.com` has one that ran out:
<http://localhost:7271/accounts/signup/?invite=seeded-expired-invitation>.

Emails are printed to the console. After changing the seed, run `make clean` and `make run`: seeding again leaves
existing records alone.

## The fakes

With `WAD_FAKE_SUBMISSIONS=1` nothing leaves your machine for KSeF, the tax offices, VIES or CEIDG. `/fake/` shows what
you sent, sets the next answer (refuse, keep processing, be unreachable) and moves the date forward, so a month can be
invoiced or a deadline passes. The date never moves back. To start on a chosen day,
today or later:

```bash
make clean
WAD_FAKE_SUBMISSIONS=1 WAD_FAKE_TODAY=2027-01-15 make run
```

The fakes accept any KSeF token, any przychód and any NIP with a valid check digit. A VAT number whose digits begin with
999 is answered not valid.

## KSeF's test environment

Without the fakes, sending needs a token from KSeF's test environment and the NIP it was issued for:

```bash
WAD_KSEF_DEV_TOKEN=... WAD_KSEF_DEV_NIP=... make seed
```

Then log in with the password again, as the token is sealed under a key that it opens.

## The demo

`make run` also serves the demo at <http://127.0.0.1:7272/>. Log in as `demo@example.com` with the password `dev`. It
needs NBP's rates to start: if NBP does not answer, run it again later. The comment above `DEMO` in
`config/settings.py` says how the demo differs.

## As a deployment runs

To see error pages instead of tracebacks, and only the months a deployment lets you invoice:

```bash
WAD_DEBUG=0 WAD_LOCAL=1 WAD_ALLOWED_HOSTS=localhost,127.0.0.1 WAD_SECRET_KEY=local \
    WAD_TWO_FACTOR_KEY=bG9jYWwtaW5zdGFuY2Utbm90LXNlY3JldC0yZmEtMzI= WAD_FAKE_SUBMISSIONS=1 make static run-app
```

## Reading the emails

[Mailpit](https://mailpit.axllent.org/) catches every message. Here it refuses addresses outside the `example.*`
domains, so you can see a delivery fail. The inbox is at <http://127.0.0.1:8025>.

```bash
docker run -d --name mailpit -p 127.0.0.1:1025:1025 -p 127.0.0.1:8025:8025 \
    axllent/mailpit:v1.34.0 --smtp-allowed-recipients '@example\.[a-z]+$'
WAD_EMAIL_HOST=127.0.0.1 WAD_EMAIL_PORT=1025 WAD_EMAIL_USER= WAD_EMAIL_PASSWORD= make run
```

To send the day's reminder emails there:

```bash
WAD_DEBUG=1 WAD_LOCAL_PORT=7271 WAD_EMAIL_HOST=127.0.0.1 WAD_EMAIL_PORT=1025 WAD_EMAIL_USER= WAD_EMAIL_PASSWORD= \
    uv run manage.py send_reminders
```

## The schemas

`make check-schemas` fails on a stored schema that differs from the published one. Run it from an address in Poland: the
Ministry's hosts drop every other connection, so CI does not run it and nothing else notices a schema republished in
place.

## The guide

The user guide's chapters are in `wad/guide/`; the docstring of `wad/guide/__init__.py` says how to write one. After a
change to a page that a picture shows, run `make screenshots`, which needs
[agent-browser](https://github.com/vercel-labs/agent-browser), and commit what changed.
