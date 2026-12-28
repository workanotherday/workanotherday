# Configuration

The variables of a deployed instance:

| Variable | Required | Default | What it does |
| --- | --- | --- | --- |
| `WAD_SECRET_KEY` | in production | - | At least 50 random characters. Whoever has it can forge the links that confirm an address, and with a copy of the database those that reset a password. |
| `WAD_TWO_FACTOR_KEY` | in production | - | 32 random bytes in base64, which encrypt the authenticator apps' secrets and the recovery codes. Keep a copy outside the server and never change it: under another key nobody can log in with the app or a recovery code. |
| `WAD_ALLOWED_HOSTS` | in production | - | Comma-separated hostnames. |
| `WAD_CANONICAL_HOST` | in production | - | The host, with `:port` if it is not 443, that reminder emails, invitations and the MCP tools link to. The instance starts without it, but `manage.py invite` refuses, the two MCP tools that save an invoice draft fail, and with a mail server no reminder is sent: the daily run logs an error instead. |
| `WAD_CLIENT_IP_HEADER` | behind a proxy | - | The header the proxy puts the visitor's address in ([The proxy](#the-proxy)). |
| `WAD_KSEF_ENVIRONMENT` | yes | - | `TEST`, `DEMO` or `PRODUCTION`: the KSeF invoices are sent to. A seller's token has to come from the same one. A rehearsal always goes to demo. |
| `WAD_JPK_GATEWAY_ENVIRONMENT` | yes | - | `TEST` or `PRODUCTION`: the gateway a JPK_EWP or JPK_V7M is filed through. |
| `WAD_EDEKLARACJE_ENVIRONMENT` | yes | - | `TEST` or `PRODUCTION`: the gateway a PIT-28, VAT-UE or VAT-UEK is sent through. |
| `WAD_EMAIL_HOST` | for mail | - | The mail provider's submission host. |
| `WAD_EMAIL_PORT` | no | `587` | `465` is TLS from the first byte, any other port STARTTLS. |
| `WAD_EMAIL_USER` | for mail | - | The submission username. |
| `WAD_EMAIL_PASSWORD` | for mail | - | The submission password. |
| `WAD_DEFAULT_FROM_EMAIL` | for mail | - | The sender of every message, on a domain verified with the provider ([Mail](#mail)). |
| `WAD_OPEN_SIGNUP` | no | `0` | `1` lets anyone sign up. Otherwise only someone invited can. |
| `WAD_EMAILS_PER_DAY` | no | no limit | How many invoice and reminder emails an account can send its buyers in a day, 0 to 1000. Staff can change it under Admin. |
| `WAD_SUPPORT_EMAIL` | no | - | The address the messages and the guide tell users to write to. |
| `WAD_DEMO_URL` | no | - | A demo for the login page to link to. |
| `WAD_CEIDG_API_KEY` | no | - | The key to CEIDG's data API, for Find my business on the seller form. It carries the name and PESEL of the person it was issued to, so treat it as a secret. |
| `WAD_SENTRY_DSN` | no | - | The Sentry project errors are reported to ([Errors](#errors)). |
| `WAD_ADDONS` | no | - | The [add-ons](addons.md) to run with, by app name, separated by commas. |
| `WAD_HSTS_SUBDOMAINS` | no | `0` | `1` has browsers refuse plain HTTP on every subdomain of the host too, for a year. Only where all of them are HTTPS. Without it, `manage.py check --deploy` warns. |
| `WAD_JPK_GATEWAY_CERTIFICATE` | no | the one shipped | The path in the container of the Ministry's public key certificate, a PEM file, for one reissued before a release includes it. |
| `WAD_DB_PATH` | no | `/app/data/db.sqlite3` in the image | The SQLite file. |
| `WAD_STATIC_ROOT` | no | `staticfiles/` | Where `collectstatic` writes. |

`WAD_DEBUG`, `WAD_LOCAL`, `WAD_LOCAL_PORT`, `WAD_FAKE_SUBMISSIONS`, `WAD_FAKE_TODAY` and `WAD_DEMO` are for
[running it locally](running-locally.md) and for a demo. Comments in `config/settings.py` say what each does.

## Running the image

Keep `/app/data` on a volume: the database there is the only record. A directory of the host mounted there has to belong
to uid 10001.

Run the published image with [compose.yaml](../compose.yaml) and Docker Compose 2.30 or later, from a
directory with it and `workanotherday.env`:

```bash
docker compose up -d
```

Or with `docker run`:

```bash
docker run -d --name workanotherday --restart unless-stopped --stop-timeout 300 \
    -p 127.0.0.1:8080:8080 -v workanotherday-data:/app/data --env-file workanotherday.env \
    ghcr.io/workanotherday/workanotherday
```

To build the image from this repository instead, run `docker build -t ghcr.io/workanotherday/workanotherday .` first.

`workanotherday.env` holds the variables, a `NAME=value` on each line, without quotes. Create it readable by you alone
(`touch workanotherday.env && chmod 600 workanotherday.env`) before you add them. These are enough to start, with
`openssl rand -base64 48` for the secret key and `openssl rand -base64 32` for the two-factor key:

```
WAD_SECRET_KEY=...
WAD_TWO_FACTOR_KEY=...
WAD_ALLOWED_HOSTS=wad.example.com
WAD_CANONICAL_HOST=wad.example.com
WAD_CLIENT_IP_HEADER=X-Forwarded-For
WAD_KSEF_ENVIRONMENT=TEST
WAD_JPK_GATEWAY_ENVIRONMENT=TEST
WAD_EDEKLARACJE_ENVIRONMENT=TEST
```

Nothing sent with `TEST` has legal effect. Set all three to `PRODUCTION` to send for real.

With the [proxy](#the-proxy) running, invite yourself and open the link it prints. Turn on two-factor authentication in
Settings, then make your account staff:

```bash
docker exec workanotherday python manage.py invite you@example.com
docker exec workanotherday python manage.py staff you@example.com
```

Staff also enter each year's [contribution bases](#every-year-the-contribution-bases).

To change a variable, run `docker compose up -d` again, or remove the container (`docker stop`, `docker rm`) and run it
again. To update, [back up](#backing-up), get the new image and do the same. Get it with `docker compose pull` or
`docker pull ghcr.io/workanotherday/workanotherday`, or `git pull` and build it again.

- **Run one copy, never more.** SQLite is a local file, and the limits on logging in are in the process's memory.
- **Keep it running.** The daily run, at 08:00 in Poland, is a thread of the application. It sends the reminder emails,
  and deletes expired sessions and unconfirmed accounts.
- **Wait 300 seconds before killing it.** Filing a JPK_EWP can take minutes, and a stop waits for it.
- **Memory:** about 150 MB idle and 300 MB after printing invoices. Reading a purchase's PDF takes up to 160 MB more.
- **Disk:** under 300 MB free the daily run logs an error. Under 200 MB no more purchase PDFs are taken.
- **Outgoing connections:**
  - HTTPS to date.nager.at (holidays), api.nbp.pl (exchange rates), ec.europa.eu (VIES) and dane.biznes.gov.pl (CEIDG)
  - HTTPS to the KSeF of the environment chosen, and to KSeF demo for rehearsals
  - HTTPS to the JPK and e-Deklaracje gateways of the environments chosen
  - HTTPS to the JPK gateway's storage, at `*.blob.core.windows.net`
  - with mail, SMTP to the mail server on `WAD_EMAIL_PORT`
  - with `WAD_SENTRY_DSN`, HTTPS to the Sentry host it names

## The proxy

The image serves plain HTTP on port 8080. A proxy in front ends TLS and sets `X-Forwarded-Proto`, without which every
request is redirected to HTTPS. A health check of `/health/` has to send `X-Forwarded-Proto: https` and an allowed host
too. For [Caddy](https://caddyserver.com/) this is enough:

```
wad.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

For nginx, with a certificate you provide:

```nginx
server {
    listen 443 ssl;
    server_name wad.example.com;
    ssl_certificate /path/to/certificate.pem;
    ssl_certificate_key /path/to/key.pem;
    client_max_body_size 10m;  # Above the application's 5 MB, so it refuses most larger files itself. 1 MB by default.

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $http_host;  # With the port, if it is not 443.
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_read_timeout 300s;  # Filing a JPK_EWP can take minutes. nginx waits 60 seconds by default.
    }
}
```

Logging in and signing up are limited by the visitor's address, which `WAD_CLIENT_IP_HEADER` says where to find. Without
it all visitors count as one: three sign-ups close sign-up for the day, and one person's wrong passwords keep everyone
out.

| Proxy | Header |
| --- | --- |
| Caddy, Traefik | `X-Forwarded-For`, set by default |
| nginx | `X-Forwarded-For`, set as above |
| Fly.io | `Fly-Client-IP` |

- Name only a header the proxy sets or adds to on every request, and let nothing reach the application but through the
  proxy. Otherwise a visitor can write the header and get round every limit.
- The last address in the header counts. With several proxies in a row, name a header the first sets and the others pass
  on, such as Cloudflare's `CF-Connecting-IP`.

## Every year: the contribution bases

ZUS contributions follow three wages announced each year. 2025 and 2026 are built in. Enter each later year, or no
składki of that year can be worked out. Staff are told when one is missing. Enter it under Admin, Contribution bases,
or from a shell:

```bash
# In December: the minimum wage, and the forecast average wage (prognozowane przeciętne wynagrodzenie).
docker exec workanotherday python manage.py social_contribution --year 2027 --minimum-wage 4950.00 --forecast-wage 10033.00
# Late in January, with the wage GUS announced. 9700.00 is an example.
docker exec workanotherday python manage.py health_contribution --year 2027 --wage 9700.00
```

- If the minimum wage rises in July, add `--minimum-wage-from-july`.
- GUS announces two fourth-quarter wages on the same day, a few grosze apart. Take the one with profit payouts
  (włącznie z wypłatami z zysku).
- Compare the contributions shown with the ones ZUS publishes. A wrong wage shows only there.
- `wad/guide/starting-a-jdg.md` quotes two of them under "The three periods". In January, update its year, both amounts,
  the links to the two wages and "more than four times higher". Each amount is the sum of what `social_contribution`
  prints for the base: the preferential one, and the full one with FP and FS.

## Moving an account here

An account moves here from another instance, such as <https://workanother.day/>, in its export:

1. On the old instance, open each invoice or return still being sent until it has an answer, and each accepted invoice
   without a UPO until it has one. Then download the export in Settings, and change nothing there afterwards: the
   export would not have it.
2. Set `WAD_KSEF_ENVIRONMENT`, `WAD_JPK_GATEWAY_ENVIRONMENT` and `WAD_EDEKLARACJE_ENVIRONMENT` here
   [as the old instance has them](#running-the-image). If they differ, the import says what to set.
3. Invite yourself and sign up. The address can be another one. Add no sellers, buyers or contracts, as an import needs
   an account without them.
4. Import the zip:

   ```bash
   docker exec -i workanotherday python manage.py import_account you@example.com < export.zip
   ```

   It imports everything or nothing, and lists what it left out.
5. Enter each seller's KSeF token again on its page, if it had one. If you had a calendar address, create a new one in
   Settings, and choose again which dates it carries.
6. Enter the [contribution bases](#every-year-the-contribution-bases) of each year after 2026.
7. Compare the figures with the old account's: the invoices and each tax year.
8. Stop using the old account. Two copies could send the same invoice twice.

Reminders of dates still due can be emailed once more.

An import reads only the format of its own release:

| Release | Format of its export |
| --- | --- |
| 0.3.0 and earlier | none, can't be imported |
| later | 1 |

If your export has another format, import it into a new instance of a release that reads it, then update that instance.
If it has none, update the old instance and export again.

## Backing up

The application makes no backups. Don't copy `db.sqlite3` while it runs: the latest records can still be in
`db.sqlite3-wal`. Have SQLite write a whole copy, and run this in a directory only you can read
(`mkdir -m 700 backups`):

```bash
docker exec workanotherday python -m sqlite3 /app/data/db.sqlite3 "VACUUM INTO '/tmp/backup.sqlite3'"
docker cp workanotherday:/tmp/backup.sqlite3 .
docker exec workanotherday rm /tmp/backup.sqlite3
```

Whoever has the copy can read every record but the KSeF tokens. To restore it, with the same `workanotherday.env` (on a
new machine, first run the container with it as in [Running the image](#running-the-image)):

```bash
docker stop workanotherday
docker cp backup.sqlite3 workanotherday:/app/data/db.sqlite3
docker run --rm --user root --volumes-from workanotherday ghcr.io/workanotherday/workanotherday \
    sh -c "chown wad: /app/data/db.sqlite3 && rm -f /app/data/db.sqlite3-wal /app/data/db.sqlite3-shm"
docker start workanotherday
```

## Mail

Mail needs all four variables marked *for mail*. Verify the domain of `WAD_DEFAULT_FROM_EMAIL` with the provider, and
publish the SPF, DKIM and DMARC records it gives you in that domain's DNS. Without them invoices land in the buyer's spam
folder.

### Running without a mail server

Given none of the four variables marked *for mail*, an instance sends nothing. The user guide then tells users to send
their invoices themselves, and to ask you for the link to set a new password, at `WAD_SUPPORT_EMAIL` if you set it. You
pass on the links:

- an invitation's: the command prints it and the Accounts page shows it;
- one to reset a password or confirm an address: it is only in the log (`docker logs workanotherday`), in its email.
  Join its lines without the `=` at each break, and send it only to the address it is for: anyone can ask for a link to
  any address.

Let only people you trust with every account read the log, and any copy of it: whoever reads such a link can use it.

Given only some of the four, it also sends nothing, the daily run logs an error, and `manage.py check --deploy` fails.

## Errors

Errors are written to stderr, and with `WAD_SENTRY_DSN` reported to Sentry too: the stack trace and the request's method
and URL, never its body, its cookies or who made it. The message can name an invoice number or an address. Errors in
`manage.py shell` and in a script of your own are not reported, nor is a command that stops with a `CommandError`: it
prints why and exits with a status other than 0.

The daily run checks in to a Sentry monitor, `send-reminders`, so a run that did not happen raises an alert. If you turn
mail off for good, delete the monitor. Give each instance a Sentry project of its own: two that share a monitor hide
that one of them has stopped.
