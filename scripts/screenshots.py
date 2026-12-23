"""The guide's screenshots, taken from a seeded run of the application.

Run it with `make screenshots`. It seeds a database of its own in a temporary directory, adds
what the seed leaves out (`_stage`), serves it, and drives agent-browser through the pages at
1280 px wide and twice the pixel density, so the pictures stay sharp on a high-density screen.
Each one is cropped to what it shows and written to static/screenshots/ as lossless WebP, which
keeps a picture of text both exact and smaller than a PNG. The run is dated on a day near today
(`_run_day`), so a run on another day shows other dates.

Needs agent-browser (https://github.com/vercel-labs/agent-browser) on the PATH.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from zoneinfo import ZoneInfo

from PIL import Image

if TYPE_CHECKING:
    from collections.abc import Generator

    from django.contrib.auth.models import User

    from wad.models import Seller

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "static" / "screenshots"
PORT = int(os.environ.get("WAD_SCREENSHOTS_PORT", "8137"))
BASE = f"http://127.0.0.1:{PORT}"
SESSION = "wad-screenshots"
WIDTH = 1280
SCALE = 2
# Tall enough that nothing on the pictures needs scrolling to.
HEIGHT = 1400
# The room left around a cropped card, the page's own gutter.
MARGIN = 16
PASSWORD = "dev"  # noqa: S105 - seed_dev's, which runs only on a local instance
SATURDAY = 5
SCRATCH_PREFIX = "wad-screenshots-"
REGISTER_ROWS = 8
LAST_DAY_DUE = 15
MAY = 5
# What the screenshots show as the buyers' addresses for invoices, on domains of their own under
# .example, which nobody can register.
BUYER_EMAILS = {"Fennwerk AG": "invoices@fennwerk.example", "Alderpine Analytics Inc.": "ap@alderpine.example"}


class Box(NamedTuple):
    """An area of the page in CSS pixels."""

    left: float
    top: float
    right: float
    bottom: float

    def around(self, margin: float) -> Box:
        return Box(self.left - margin, self.top - margin, self.right + margin, self.bottom + margin)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with seeded_run() as (ids, day):
        # Each cropped to what its caption names.
        viewport(HEIGHT)
        _contracts_and_invoices(ids)
        _taxes(f"/sellers/{ids['seller']}", ids["tax_month"], int(ids["tax_year"]), day.year - 1)
        _two_factor()


@contextlib.contextmanager
def seeded_run() -> Generator[tuple[dict[str, str], datetime.date]]:
    """The application on a scratch database, seeded, staged and served, with the browser logged in to
    the seed's account: the ids the pages are addressed by, and the day the run is dated on."""
    with tempfile.TemporaryDirectory(prefix=SCRATCH_PREFIX) as scratch:
        day = _run_day()
        env = _environment(Path(scratch), day)
        _manage(env, "migrate", "--verbosity", "0")
        _manage(env, "seed_dev")
        ids = _stage(env, day)

        _check_port_free()
        server = subprocess.Popen(  # noqa: S603
            [*_manage_command(), "runserver", "--noreload", f"127.0.0.1:{PORT}"],
            env=env,
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            _wait_for(server)
            log_in("dev@example.com")
            # An invoice only the scratch database has, so it is this run's server being photographed.
            open_page(f"/invoices/{ids['accepted']}/")
            if not browser("get", "title").startswith("Invoice "):
                sys.exit(f"{BASE} is not serving the scratch database.")

            yield ids, day
        finally:
            server.terminate()
            server.wait()
            browser("close", check=False)


def _environment(scratch: Path, day: datetime.date) -> dict[str, str]:
    """The seed's development settings, the scratch database, and nothing that reaches outside.

    The NIP and the KSeF token are fixed rather than taken from a developer's environment, so the
    pictures are the same for everyone and show no real token or NIP; with no mail server, mail
    goes to the console. KSeF and the JPK gateway are the fakes, for the business clock they bring:
    the run is dated on a day up to the 15th, so the month a picture shows is due, not late.
    """
    env = {name: value for name, value in os.environ.items() if not name.startswith("WAD_EMAIL_")}
    env.update(
        WAD_DEBUG="1",
        WAD_DB_PATH=str(scratch / "db.sqlite3"),
        WAD_KSEF_DEV_NIP="5206611611",
        WAD_KSEF_DEV_TOKEN="screenshots",  # noqa: S106 - a stand-in, sealed so the pages offer sending
        WAD_FAKE_SUBMISSIONS="1",
        WAD_FAKE_TODAY=day.isoformat(),
    )
    return env


def _run_day() -> datetime.date:
    """The day the run is dated on: today up to the 15th, or else the 14th of next month.

    A month's ryczałt, składki and DRA are due by the 20th of the month after it, so on any day up
    to the 15th the latest month is still due, with days to spare, and the pictures show no tax as
    late. Except in May: April's DRA carries the year's health settlement and is filled in by
    hand, so a May run would picture March, which is late by then; it runs on 14 June instead.
    The business clock runs forward only, so the day is never before today.
    """
    today = datetime.datetime.now(tz=ZoneInfo("Europe/Warsaw")).date()
    day = today if today.day <= LAST_DAY_DUE else _next_month(today).replace(day=LAST_DAY_DUE - 1)
    if day.month == MAY:
        return _next_month(day).replace(day=LAST_DAY_DUE - 1)

    return day


def _next_month(day: datetime.date) -> datetime.date:
    """The first of the month after this day's."""
    return (day.replace(day=1) + datetime.timedelta(days=31)).replace(day=1)


def weekday_from(day: datetime.date) -> datetime.date:
    """The first day from this one that is not a Saturday or a Sunday."""
    while day.weekday() >= SATURDAY:
        day += datetime.timedelta(days=1)

    return day


def _stage(env: dict[str, str], today: datetime.date) -> dict[str, str]:
    """Add what the seed leaves out and the pictures need, and write the ids the pages are addressed by.

    - Days off early in the year, so the calendar's first months show a booked day, a week off
      and a half day beside the holidays.
    - A month whose DRA is not filed and whose ryczałt is not paid, for its steps and its transfer
      details: the seed records a month as filed and paid on the 20th after it.
    - An invoice KSeF accepted, sent by the second seller, with that seller's KSeF token. The seed
      leaves the KSeF contract a draft, as nobody gave a verdict on it; here the second seller's
      first month is drawn up and settled with a KSeF number of the right shape, its payment not
      yet due. That seller's taxes are in no picture, so the first seller's figures stay the seed's.
    - Buyers' email addresses on domains of their own (BUYER_EMAILS), as an invoice's steps show.
    - Last year's JPK_EWP as filed and nothing since: the seed sends two corrections to the fake
      gateway, one refused and one in flight, and while one is in flight no correction can be
      produced, which is the step the guide's picture shows.

    Into the scratch database `main` has just made and seeded, the only one Django is set up
    against in this process.
    """
    sys.path.insert(0, str(ROOT))
    os.environ.update(env, DJANGO_SETTINGS_MODULE="config.settings")
    import django

    django.setup()

    from django.contrib.auth.models import User

    from wad import keys
    from wad.drafting import DraftLine, draw_up
    from wad.fakes.clock import real_today
    from wad.management.commands import seed_dev
    from wad.models import Buyer, Contract, Filing, Invoice, Seller, TimeOff

    user = User.objects.get(username=seed_dev.USERNAME)
    for name, email in BUYER_EMAILS.items():
        Buyer.objects.filter(user=user, name=name).update(email=email)

    chf = Contract.objects.get(user=user, name=seed_dev.CHF_CONTRACT_NAME)
    february = datetime.date(today.year, 2, 15)
    week_off = february + datetime.timedelta(days=-february.weekday() % 7)
    for day, hours in (
        (weekday_from(datetime.date(today.year, 1, 7)), 8),
        *((week_off + datetime.timedelta(days=offset), 8) for offset in range(5)),
        (weekday_from(datetime.date(today.year, 3, 9)), 4),
    ):
        TimeOff.objects.get_or_create(contract=chf, date=day, defaults={"hours": hours})

    _require_pln_figures(user)
    tax_month = _reopen_latest_month(chf.seller, today)
    Filing.objects.filter(
        seller=chf.seller, year=today.year - 1, state__in=(Filing.State.SENDING, Filing.State.REJECTED)
    ).delete()

    relief = Seller.objects.get(user=user, name=seed_dev.RELIEF_SELLER_NAME)
    keys.seal(relief, "screenshots", keys.unlock(user, seed_dev.PASSWORD))
    relief.save(update_fields=["ksef_token_sealed"])
    relief_contract = Contract.objects.get(user=user, name=seed_dev.RELIEF_CONTRACT_NAME)
    accepted = draw_up(
        relief_contract,
        relief_contract.start_date,
        {
            "issue_date": today,
            "due_date": today,
            "currency": relief_contract.currency,
            "account_holder": relief.name,
            "iban": seed_dev.IBAN,
            "bic": seed_dev.BIC,
        },
        [DraftLine(seed_dev.DESCRIPTION, seed_dev.D("21.5"), relief_contract.rate, relief_contract.line_unit)],  # ty: ignore[invalid-argument-type]
    )
    issued = accepted.period_end + datetime.timedelta(days=2)
    Invoice.objects.filter(pk=accepted.pk).update(
        state=Invoice.State.ACCEPTED,
        issue_date=issued,
        due_date=issued + datetime.timedelta(days=seed_dev.PAYMENT_DAYS),
        ksef_number=ksef_number(relief.nip, issued),
        upo=seed_dev.SEEDED_UPO,
    )

    ksef = Contract.objects.get(user=user, name=seed_dev.KSEF_CONTRACT_NAME)
    # Paid by the real today, so its rates are NBP's own: the fake's later ones fall on holidays too.
    paid = Invoice.objects.filter(contract=chf, paid_on__lte=real_today()).latest("period_start")
    ids = {
        "seller": chf.seller.pk,
        "chf": chf.pk,
        "hourly": Contract.objects.get(user=user, name=seed_dev.HOURLY_CONTRACT_NAME).pk,
        "draft": Invoice.objects.get(contract=ksef, state=Invoice.State.DRAFT).pk,
        "accepted": accepted.pk,
        "paid": paid.pk,
        "tax_month": f"{tax_month.year}/months/{tax_month.month}",
        # The year the month is in, which in January is the year before the run's.
        "tax_year": tax_month.year,
    }
    return {name: str(value) for name, value in ids.items()}


def _require_pln_figures(user: User) -> None:
    """Stop if the seed was left short of a PLN figure, NBP having been out of reach.

    A month with its invoice unconverted shows no przychód and no ryczałt, and is recorded unpaid;
    a payment unconverted leaves out its exchange difference. Either is a picture of figures that
    are wrong.
    """
    from wad import ewidencja
    from wad.models import Invoice, Seller

    for seller in Seller.objects.filter(user=user, country="PL"):
        if missing := ewidencja.incomplete(seller):
            sys.exit(f"{len(missing)} invoices of {seller.name} have no PLN figure: NBP did not answer. Run again.")

        payments = Invoice.objects.filter(seller=seller, paid_on__isnull=False, payment_pln__isnull=True)
        if unconverted := payments.exclude(currency="PLN").count():
            sys.exit(f"{unconverted} payments to {seller.name} have no PLN figure: NBP did not answer. Run again.")


def ksef_number(nip: str, day: datetime.date) -> str:
    """A KSeF number as KSeF gives one: NIP, date, twelve hex digits, and the CRC-8 of all that.

    The twelve digits come from the NIP and the day, so a run on the same day gives the same number.
    """
    from wad.fakes.ksef import _crc8

    stem = f"{nip}-{day:%Y%m%d}-{hashlib.sha256(f'{nip}{day}'.encode()).hexdigest()[:12].upper()}"

    return f"{stem}-{_crc8(stem.encode()):02X}"


def _reopen_latest_month(seller: Seller, today: datetime.date) -> datetime.date:
    """The month before the run's, its DRA's filing and its payments undone, so it is due.

    Stops the run when the month owes no ryczałt or no DRA the page offers as a file: April's
    carries the year's health settlement, and a month of a year whose contribution bases the
    application does not hold yet has no figures to file. The pictures would otherwise show a
    month that is late.
    """
    from wad import dra, obligations
    from wad.models import ContributionDeclaration, ContributionPayment, TaxPayment

    month = (today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
    ContributionDeclaration.objects.filter(seller=seller, month=month).delete()
    ContributionPayment.objects.filter(seller=seller, covers=month).delete()
    TaxPayment.objects.filter(seller=seller, covers=month).delete()

    months = obligations.schedule(seller, month.year, frozenset(), today=today).months
    due = next(each for each in months if each.month == month.month)
    if not due.owes_declaration or not due.tax:
        sys.exit(f"{month:%B %Y} owes no ryczałt or DRA, so it cannot be pictured as due.")
    if reason := dra.refusal(due, seller, today=today):
        sys.exit(f"{month:%B %Y} has no DRA to download: {reason}")

    return month


def _manage_command() -> list[str]:
    return ["uv", "run", "--quiet", "manage.py"]


def _manage(env: dict[str, str], *args: str) -> str:
    return subprocess.run(  # noqa: S603
        [*_manage_command(), *args], env=env, cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout


def _check_port_free() -> None:
    """Refuse a port something already listens on, which would be photographed in place of the scratch run."""
    with socket.socket() as probe:
        # As the server binds, so a closed connection still waiting out its time does not count.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", PORT))
        except OSError:
            sys.exit(f"Port {PORT} is taken; set WAD_SCREENSHOTS_PORT to a free one.")


def _wait_for(server: subprocess.Popen[bytes]) -> None:
    for _ in range(60):
        if server.poll() is not None:
            sys.exit(f"The server on {BASE} exited with {server.returncode}.")
        try:
            with urllib.request.urlopen(f"{BASE}/health/", timeout=1):  # noqa: S310
                return
        except urllib.error.URLError, ConnectionError:
            time.sleep(0.5)
    sys.exit(f"The server did not answer on {BASE}.")


def browser(*args: str, check: bool = True) -> str:
    result = subprocess.run(  # noqa: S603
        ["agent-browser", "--session", SESSION, *args],  # noqa: S607
        # British English, for the dates the browser draws itself in a date field.
        env={**os.environ, "LANG": "en_GB.UTF-8", "LANGUAGE": "en_GB"},
        check=False,
        capture_output=True,
        text=True,
    )
    if check and result.returncode:
        sys.exit(f"agent-browser {' '.join(args)}: {result.stdout}{result.stderr}")
    return result.stdout


def open_page(path: str) -> None:
    browser("open", f"{BASE}{path}")
    browser("wait", "--load", "networkidle")


def log_in(email: str) -> None:
    browser("--args", "--lang=en-GB", "open", f"{BASE}/accounts/login/")
    browser("fill", "#id_login", email)
    browser("fill", "#id_password", PASSWORD)
    browser("click", "form button[type=submit]")
    browser("wait", "--url", "**/")
    browser("wait", "--load", "networkidle")


def _blur() -> None:
    """Leave the field filled last, so the picture shows no caret or focus ring."""
    browser("eval", "document.activeElement.blur()")


def viewport(height: int) -> None:
    browser("set", "viewport", str(WIDTH), str(height), str(SCALE))


def box(selector: str) -> Box:
    data = json.loads(browser("--json", "get", "box", selector))["data"]
    return Box(data["x"], data["y"], data["x"] + data["width"], data["y"] + data["height"])


def _span(top: str, bottom: str) -> Box:
    """The page's column from one element's top to another's bottom, the gutter around them kept."""
    column = box("main")
    return Box(
        column.left,
        box(top).top - MARGIN,
        column.right,
        box(bottom).bottom + MARGIN,
    )


def save(name: str, area: Box, directory: Path = OUT) -> None:
    with tempfile.TemporaryDirectory() as scratch:
        capture = Path(scratch) / "capture.png"
        browser("screenshot", str(capture))
        with Image.open(capture) as image:
            left, top, right, bottom = (round(edge * SCALE) for edge in area)
            # Image.crop pads what lies outside the capture with black rather than failing.
            if left < 0 or top < 0 or right > image.width or bottom > image.height:
                sys.exit(
                    f"{name}: {area} runs outside the {image.width // SCALE} by {image.height // SCALE} px captured."
                )
            crop = image.crop((left, top, right, bottom))
            crop.save(directory / f"{name}.webp", "WEBP", lossless=True, quality=100, method=6)
    print(f"{name}.webp {crop.width}x{crop.height}")


def _contracts_and_invoices(ids: dict[str, str]) -> None:
    open_page(f"/contracts/{ids['chf']}/")
    save("contract-calendar-year", _span("main nav.segmented", "#calendar-grid .card"))
    open_page(f"/contracts/{ids['hourly']}/")
    save("contract-calendar-hours", _span("main p.label", "#calendar-grid .card"))

    open_page(f"/invoices/{ids['draft']}/")
    save("invoice-draft", _span("main h1", "main table"))
    open_page(f"/invoices/{ids['paid']}/")
    save("invoice-pln", box("aside > section.card").around(MARGIN))
    open_page(f"/invoices/{ids['accepted']}/")
    save("ksef-accepted", box("aside ol.steps").around(MARGIN))


def _taxes(seller: str, month: str, year: int, last_year: int) -> None:
    """The tax pages of the year the month is in, and the JPK_EWP and the PIT-28 of the last year
    the seed closed."""
    open_page(f"{seller}/taxes/{year}/")
    save("taxes-year", _span("main h1", "main section.mt-8"))
    open_page(f"{seller}/taxes/{month}/")
    box('a[href$="/declaration/file/"]')  # The DRA's download is there, or the run stops.
    save("taxes-month-ryczalt", box("main section .card").around(MARGIN))
    save("taxes-month-dra", box("aside .card").around(MARGIN))
    browser("click", 'button[data-opens="tax-dialog"]')
    browser("wait", "dialog[open]")
    save("taxes-month-transfers", box("dialog[open]"))
    # This year's, its eight newest entries; early in a year, before it has as many, last year's.
    open_page(f"{seller}/taxes/{year}/register/")
    if int(browser("get", "count", "main tbody tr").strip()) < REGISTER_ROWS:
        open_page(f"{seller}/taxes/{year - 1}/register/")
    save("taxes-register", _span("main h1", f"main tbody tr:nth-child({REGISTER_ROWS})"))
    open_page(f"{seller}/taxes/{last_year}/jpk/")
    browser("find", "text", "Produce a correction", "click")
    browser("wait", "--text", "Przychód in your PIT return")
    browser("fill", "#revenue", "123456.78")
    _blur()
    save("taxes-jpk-send", box("aside ol.steps").around(MARGIN))
    # Last year's return, produced as its tab offers it: the first until 30 April, a correction of
    # the one seeded as filed after.
    open_page(f"{seller}/taxes/{last_year}/pit-28/")
    browser("eval", "document.querySelector('[data-opens=\"correction-dialog\"]')?.click()")
    browser("eval", "const box = document.getElementById('pouczenia'); box.checked = true; box.form.requestSubmit()")
    browser("wait", "--text", "Przychód in your PIT return")
    browser("fill", "#revenue", "123456.78")
    _blur()
    save("taxes-pit28-send", box("aside ol.steps").around(MARGIN))


def _two_factor() -> None:
    open_page("/accounts/2fa/totp/activate/")
    browser("fill", "#id_password", PASSWORD)
    browser("click", "main form button[type=submit]")
    browser("wait", "--url", "**/totp/activate/")
    browser("wait", "--load", "networkidle")
    card = box("main form .card")
    save("account-two-factor", Box(card.left, card.top, card.right, box("main form").bottom).around(MARGIN))


if __name__ == "__main__":
    main()
